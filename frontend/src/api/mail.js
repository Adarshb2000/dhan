import api from './client.js'

export async function getMailAddress() {
  const { data } = await api.get('/mail/address')
  return data
}

export async function rotateMailAddress() {
  const { data } = await api.post('/mail/address/rotate')
  return data
}

// The wrapped key bundle (with public_key) or null when the user has none yet.
export async function getMailKey() {
  const { data } = await api.get('/mail/key')
  return data
}

export async function listMailMessages(cursor) {
  const params = { limit: 30 }
  if (cursor) {
    params.before = cursor.before
    params.before_id = cursor.before_id
  }
  const { data } = await api.get('/mail/messages', { params })
  return data
}

// { raw_sealed, transport_tls }
export async function getMailRaw(id) {
  const { data } = await api.get(`/mail/messages/${id}/raw`)
  return data
}

export async function deleteMailMessage(id) {
  await api.delete(`/mail/messages/${id}`)
}

export async function deleteAllMail() {
  await api.delete('/mail/messages', { data: { confirm: 'delete all' } })
}
