import api from './client.js'

export async function listTags() {
  const { data } = await api.get('/tags')
  return data
}

export async function createTag(payload) {
  const { data } = await api.post('/tags', payload)
  return data
}

export async function updateTag(tagId, payload) {
  const { data } = await api.put(`/tags/${tagId}`, payload)
  return data
}

export async function deleteTag(tagId) {
  await api.delete(`/tags/${tagId}`)
}
