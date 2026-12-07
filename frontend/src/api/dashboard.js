import api from './client.js'

// All figures are in the user's default currency, computed fresh by the API.
export async function getSummary(period = 'monthly') {
  const { data } = await api.get('/dashboard/summary', { params: { period } })
  return data
}

export async function getSpendingByCategory(params = {}) {
  const { data } = await api.get('/dashboard/spending-by-category', { params })
  return data
}

export async function getSpendingTrend(months = 6) {
  const { data } = await api.get('/dashboard/spending-trend', { params: { months } })
  return data
}

export async function getBudgetProgress() {
  const { data } = await api.get('/dashboard/budget-progress')
  return data
}

export async function getRecent(limit = 8) {
  const { data } = await api.get('/dashboard/recent', { params: { limit } })
  return data
}

export async function getAccountBalances() {
  const { data } = await api.get('/dashboard/account-balances')
  return data
}
