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

// Either a temporary `password`, or `sendEmail`: the account gets an emailed set-password link and no password is shown.
export async function resetUserPassword(id, { password, sendEmail }) {
  const { data } = await api.post(`/admin/users/${id}/reset-password`, sendEmail ? { send_email: true } : { password })
  return data
}

// Users with an emailed link that still works: [{ user_id, purpose, link_until }].
export async function listPendingLinks() {
  const { data } = await api.get('/admin/users/links')
  return data
}

// A new link, emailed (the earlier one stops working). Used by Send again and Try again.
// Returns { emailed, email_error, link, link_until, user_id, username, name, email, purpose }.
export async function sendPasswordLink(id, purpose) {
  const { data } = await api.post(`/admin/users/${id}/password-link`, purpose ? { purpose } : {})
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

// action: 'create-account' | 'reset-password'. Returns { user_id, username, name, email, password, purpose, emailed,
// email_error, link }; the password only this once. With `sendEmail` there is no password: a link is emailed instead.
export async function handleRequest(id, action, { sendEmail = false } = {}) {
  const { data } = await api.post(`/admin/users/requests/${id}/${action}`, sendEmail ? { send_email: true } : undefined)
  return data
}

export async function dismissRequest(id) {
  await api.post(`/admin/users/requests/${id}/dismiss`)
}
