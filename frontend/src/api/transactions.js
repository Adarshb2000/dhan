import api from './client.js'

export async function listTransactions(params = {}) {
  const query = { ...params }
  if (Array.isArray(query.tag_ids) && query.tag_ids.length) {
    query.tag_ids = query.tag_ids.join(',')
  }
  const { data } = await api.get('/transactions', { params: query })
  return data
}

export async function getTransaction(transactionId) {
  const { data } = await api.get(`/transactions/${transactionId}`)
  return data
}

export async function createTransaction(payload) {
  const { data } = await api.post('/transactions', payload)
  return data
}

export async function updateTransaction(transactionId, payload) {
  const { data } = await api.put(`/transactions/${transactionId}`, payload)
  return data
}

export async function deleteTransaction(transactionId) {
  await api.delete(`/transactions/${transactionId}`)
}

export async function addTransactionTags(transactionId, tagIds) {
  const { data } = await api.post(`/transactions/${transactionId}/tags`, { tag_ids: tagIds })
  return data
}

export async function removeTransactionTag(transactionId, tagId) {
  await api.delete(`/transactions/${transactionId}/tags/${tagId}`)
}
