// The single place money is rendered. One locale, one formatter, no
// per-component Intl guessing (NEXT_TASK §22). Display only — arithmetic on
// money happens in the backend with Decimal.
const LOCALE = 'en-IN'

const formatters = new Map()

function formatterFor(currency) {
  let fmt = formatters.get(currency)
  if (!fmt) {
    fmt = new Intl.NumberFormat(LOCALE, { style: 'currency', currency })
    formatters.set(currency, fmt)
  }
  return fmt
}

export function formatMoney(amount, currency = 'INR') {
  const value = Number(amount)
  if (!Number.isFinite(value)) return ''
  return formatterFor(currency).format(value)
}

// Secondary figure for mixed-currency lists: the default-currency equivalent,
// or '' when the native currency already is the default (nothing to add).
export function formatDefaultEquivalent(amountInDefault, currency, defaultCurrency) {
  // null = the backend had no rate: show the native amount only.
  if (amountInDefault == null || !defaultCurrency || currency === defaultCurrency) return ''
  const text = formatMoney(amountInDefault, defaultCurrency)
  return text ? `≈ ${text}` : ''
}
