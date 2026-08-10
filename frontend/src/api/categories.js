import api from './client.js'

export async function listCategories() {
  const { data } = await api.get('/categories')
  return data
}

export async function getCategoryTree() {
  const { data } = await api.get('/categories/tree')
  return data
}

export async function getAggregatedTree({ from, to } = {}) {
  const params = {}
  if (from) params.from = from
  if (to) params.to = to
  const { data } = await api.get('/categories/tree/aggregated', { params })
  return data
}

export async function createCategory(payload) {
  const { data } = await api.post('/categories', payload)
  return data
}

export async function updateCategory(categoryId, payload) {
  const { data } = await api.put(`/categories/${categoryId}`, payload)
  return data
}

export async function moveCategory(categoryId, payload) {
  const { data } = await api.post(`/categories/${categoryId}/move`, payload)
  return data
}

export async function deleteCategory(categoryId) {
  await api.delete(`/categories/${categoryId}`)
}
