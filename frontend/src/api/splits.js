import api from './client.js'

export async function listTransactionSplits(transactionId) {
  const { data } = await api.get(`/transactions/${transactionId}/splits`)
  return data
}

export async function createSplit(transactionId, payload) {
  const { data } = await api.post(`/transactions/${transactionId}/splits`, payload)
  return data
}

export async function getSplitSummary() {
  const { data } = await api.get('/splits/summary')
  return data
}

export async function listSplits({ personName, isSettled } = {}) {
  const params = {}
  if (personName) params.person_name = personName
  if (isSettled !== undefined) params.is_settled = isSettled
  const { data } = await api.get('/splits', { params })
  return data
}

export async function settleSplit(splitId, payload) {
  const { data } = await api.post(`/splits/${splitId}/settle`, payload)
  return data
}

export async function deleteSplit(splitId) {
  await api.delete(`/splits/${splitId}`)
}
