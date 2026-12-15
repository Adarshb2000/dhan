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

export async function applyImport(importId, { force = false, accountId } = {}) {
  const { data } = await api.post(
    `/investments/imports/${importId}/apply`,
    accountId ? { account_id: accountId } : null,
    { params: force ? { force: true } : {} },
  )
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

export async function listImports(status) {
  const { data } = await api.get('/investments/imports', { params: status ? { status } : {} })
  return data
}

export async function unlockImport(importId, { password, remember }) {
  const { data } = await api.post(`/investments/imports/${importId}/unlock`, { password, remember })
  return data
}

export async function getImport(importId) {
  const { data } = await api.get(`/investments/imports/${importId}`)
  return data
}

export async function undoTrade(tradeId) {
  const { data } = await api.post(`/investments/trades/${tradeId}/undo`)
  return data
}

export async function assignTradeAccount(tradeId, accountId) {
  const { data } = await api.post(`/investments/trades/${tradeId}/account`, { account_id: accountId })
  return data
}
