import api from './client.js'

export async function updateProfile(payload) {
  const { data } = await api.patch('/auth/me', payload)
  return data
}

export async function getAuthConfig() {
  const { data } = await api.get('/auth/config')
  return data
}

export async function getMe() {
  const { data } = await api.get('/auth/me')
  return data
}

// Returns { access_token, user }: the old token stops working, so the caller must store the new one.
export async function changeCredentials({ currentPassword, newPassword, newUsername }) {
  const { data } = await api.post('/auth/change-credentials', {
    current_password: currentPassword,
    new_password: newPassword,
    ...(newUsername ? { new_username: newUsername } : {}),
  })
  return data
}

// Transactions exist -> the default currency is locked. Uses the list total.
export async function countTransactions() {
  const { data } = await api.get('/transactions', { params: { per_page: 1 } })
  return data.total
}

// Idempotent. Marks the first sign-in Set up page as done and returns the updated user.
export async function completeSetup() {
  const { data } = await api.post('/auth/me/setup-complete')
  return data
}

// Deletes this user's data (not the account). The server checks the password and rate-limits wrong guesses.
export async function resetData(password) {
  const { data } = await api.post('/auth/reset-data', { password })
  return data
}

// Both answer with the same text whatever the server knows about the person; show that text.
export async function requestAccess(payload) {
  const { data } = await api.post('/auth/access-requests', payload)
  return data.detail
}

export async function requestPassword(identifier) {
  const { data } = await api.post('/auth/password-requests', { identifier })
  return data.detail
}

// The set-password page. `check` gives { purpose, username, name } or fails with 410 when the link is used or expired.
export async function checkPasswordLink(token) {
  const { data } = await api.post('/auth/password-links/check', { token })
  return data
}

// Sets the password and signs in: returns the same body as /auth/login.
export async function usePasswordLink(token, newPassword, deviceId) {
  const { data } = await api.post('/auth/password-links/use', {
    token,
    new_password: newPassword,
    ...(deviceId ? { device_id: deviceId } : {}),
  })
  return data
}
