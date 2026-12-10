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

// Starter budgets: the last 3 full months of the user's own spending, per group, rounded up to 500.
export async function getBudgetSuggestions() {
  const { data } = await api.get('/budgets/suggestions')
  return data
}

export async function applyBudgetSuggestions(picks) {
  const { data } = await api.post('/budgets/suggestions', { picks })
  return data
}

// Once per user, on the first open of the Budgets page. Returns the budgets it made (usually none).
export async function autoSetupBudgets() {
  const { data } = await api.post('/budgets/auto-setup')
  return data
}
