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

// Past ATM withdrawals that would move into this Cash account, and the move (a few hundred per press).
export async function atmHistory(accountId) {
  const { data } = await api.get(`/accounts/${accountId}/cash/atm-history`)
  return data
}

export async function moveAtmHistory(accountId) {
  const { data } = await api.post(`/accounts/${accountId}/cash/atm-history`)
  return data
}

export async function deleteAccount(accountId) {
  await api.delete(`/accounts/${accountId}`)
}

// Senders linked to an account (a wallet's mail address or SMS sender ID): list, link a Review item's verified sender, remove.
export async function listSenders(accountId) {
  const { data } = await api.get(`/accounts/${accountId}/senders`)
  return data
}

export async function addSender(accountId, taskId) {
  const { data } = await api.post(`/accounts/${accountId}/senders`, { task_id: taskId })
  return data
}

// Link a mail address typed by the owner (Phase 22.21). The answer says how many waiting items the new link booked.
export async function addSenderAddress(accountId, address) {
  const { data } = await api.post(`/accounts/${accountId}/senders`, { address })
  return data
}

export async function removeSender(accountId, linkId) {
  await api.delete(`/accounts/${accountId}/senders/${linkId}`)
}

// Set balance (Phase 22.17): the figure as the account shows it (a card that owes 5,000 is -5,000).
export async function setBalancePreview(accountId) {
  const { data } = await api.get(`/accounts/${accountId}/set-balance`)
  return data
}

export async function setBalance(accountId, balance) {
  const { data } = await api.post(`/accounts/${accountId}/set-balance`, { balance })
  return data
}
