import api from './client.js'

export async function listPending({ signal } = {}) {
  const { data } = await api.get('/review/pending', { signal })
  return data
}

export async function listAutoMerged(days = 30, { signal } = {}) {
  const { data } = await api.get('/review/auto-merged', { params: { days }, signal })
  return data
}

export async function getReviewCount({ signal } = {}) {
  const { data } = await api.get('/review/count', { signal })
  return data.pending
}

export async function approveTransaction(id) {
  const { data } = await api.post(`/review/transactions/${id}/approve`)
  return data
}

export async function discardTransaction(id) {
  const { data } = await api.post(`/review/transactions/${id}/discard`)
  return data
}

export async function editTransaction(id, payload) {
  const { data } = await api.post(`/review/transactions/${id}/edit`, payload)
  return data
}

export async function mergeTask(taskId) {
  const { data } = await api.post(`/review/tasks/${taskId}/merge`)
  return data
}

export async function unmergeTask(taskId) {
  const { data } = await api.post(`/review/tasks/${taskId}/unmerge`)
  return data
}

export async function dismissTask(taskId) {
  const { data } = await api.post(`/review/tasks/${taskId}/dismiss`)
  return data
}

export async function createFromTask(taskId, accountId, overrides) {
  const body = { account_id: accountId }
  if (overrides && Object.keys(overrides).length) body.overrides = overrides
  const { data } = await api.post(`/review/tasks/${taskId}/create`, body)
  return data
}

// The file endpoint needs the auth header, so it goes through the axios client
// as a blob (an <img src> / <iframe src> could not send it).
export async function fetchReceiptBlob(taskId, { signal } = {}) {
  const { data } = await api.get(`/ai/receipts/${taskId}/file`, {
    responseType: 'blob',
    signal,
    timeout: 60000,
  })
  return data
}
