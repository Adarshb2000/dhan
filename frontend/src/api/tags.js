import api from './client.js'

export async function listTags() {
  const { data } = await api.get('/tags')
  return data
}
