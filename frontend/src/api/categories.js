import api from './client.js'

export async function listCategories() {
  const { data } = await api.get('/categories')
  return data
}
