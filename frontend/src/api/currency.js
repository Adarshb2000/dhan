import api from './client.js'

export async function getRates(base) {
  const { data } = await api.get('/currency/rates', { params: base ? { base } : {} })
  return data
}

export async function convertCurrency({ amount, from, to }) {
  const { data } = await api.get('/currency/convert', { params: { amount, from, to } })
  return data
}
