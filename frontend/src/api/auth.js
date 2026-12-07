import api from './client.js'

export async function updateProfile(payload) {
  const { data } = await api.patch('/auth/me', payload)
  return data
}

export async function changePassword(currentPassword, newPassword) {
  await api.post('/auth/change-password', {
    current_password: currentPassword,
    new_password: newPassword,
  })
}

// Transactions exist -> the default currency is locked. Uses the list total.
export async function countTransactions() {
  const { data } = await api.get('/transactions', { params: { per_page: 1 } })
  return data.total
}
