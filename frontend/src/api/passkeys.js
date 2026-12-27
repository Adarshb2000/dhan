import api from './client.js'

export async function listPasskeys() {
  const { data } = await api.get('/auth/passkeys')
  return data
}

// Checks the password, then returns { options, prf_salt } for navigator.credentials.create.
export async function passkeyRegisterOptions(password) {
  const { data } = await api.post('/auth/passkeys/register/options', { password })
  return data
}

export async function passkeyRegisterVerify(body) {
  const { data } = await api.post('/auth/passkeys/register/verify', body)
  return data
}

export async function renamePasskey(id, name) {
  const { data } = await api.patch(`/auth/passkeys/${id}`, { name })
  return data
}

export async function removePasskey(id, password) {
  await api.delete(`/auth/passkeys/${id}`, { data: { password } })
}

export async function setPasskeyWrap(id, keyId, wrapped) {
  const { data } = await api.put(`/auth/passkeys/${id}/wrap`, { mail_key_id: keyId, mail_key_wrapped: wrapped })
  return data
}

export async function passkeyLoginOptions() {
  const { data } = await api.post('/auth/passkeys/login/options')
  return data
}

export async function passkeyLoginVerify(credential, deviceId) {
  const { data } = await api.post('/auth/passkeys/login/verify', {
    credential,
    ...(deviceId ? { device_id: deviceId } : {}),
  })
  return data
}
