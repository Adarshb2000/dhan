import api from './client.js'

export async function listBudgets({ includeInactive = false } = {}) {
  const { data } = await api.get('/budgets', {
    params: { include_inactive: includeInactive || undefined },
  })
  return data
}

export async function getBudget(budgetId) {
  const { data } = await api.get(`/budgets/${budgetId}`)
  return data
}

export async function createBudget(payload) {
  const { data } = await api.post('/budgets', payload)
  return data
}

export async function updateBudget(budgetId, payload) {
  const { data } = await api.put(`/budgets/${budgetId}`, payload)
  return data
}

export async function deleteBudget(budgetId) {
  await api.delete(`/budgets/${budgetId}`)
}
