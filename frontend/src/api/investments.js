import api from './client.js'

export async function getPortfolio(accountId) {
  const { data } = await api.get('/investments/portfolio', {
    params: accountId ? { account_id: accountId } : {},
  })
  return data
}

// Multipart upload: the browser sets the boundary, so no explicit Content-Type.
export async function uploadHoldings({ accountId, file, asOf }) {
  const form = new FormData()
  form.append('account_id', accountId)
  form.append('file', file, file.name)
  if (asOf) form.append('as_of', asOf)
  const { data } = await api.post('/investments/imports', form, { timeout: 60000 })
  return data
}

export async function applyImport(importId, { force = false } = {}) {
  const { data } = await api.post(`/investments/imports/${importId}/apply`, null, {
    params: force ? { force: true } : {},
  })
  return data
}

export async function discardImport(importId) {
  const { data } = await api.post(`/investments/imports/${importId}/discard`)
  return data
}

export async function refreshPrices() {
  const res = await api.post('/investments/prices/refresh', null, { timeout: 120000 })
  // 202: the server is still fetching; it finishes in the background.
  return { ...res.data, running: res.status === 202 }
}
