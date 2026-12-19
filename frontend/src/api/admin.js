import api from './client.js'

export async function listUsers() {
  const { data } = await api.get('/admin/users')
  return data
}

export async function createUser(payload) {
  const { data } = await api.post('/admin/users', payload)
  return data
}

export async function updateUser(id, payload) {
  const { data } = await api.patch(`/admin/users/${id}`, payload)
  return data
}

export async function resetUserPassword(id, password) {
  const { data } = await api.post(`/admin/users/${id}/reset-password`, { password })
  return data
}

export async function deleteUser(id, confirmUsername) {
  await api.delete(`/admin/users/${id}`, { data: { confirm_username: confirmUsername } })
}

// Pending access and password requests, oldest first.
export async function listRequests() {
  const { data } = await api.get('/admin/users/requests')
  return data
}

// action: 'create-account' | 'reset-password'. Returns { username, name, email, password }; the password only this once.
export async function handleRequest(id, action) {
  const { data } = await api.post(`/admin/users/requests/${id}/${action}`)
  return data
}

export async function dismissRequest(id) {
  await api.post(`/admin/users/requests/${id}/dismiss`)
}
