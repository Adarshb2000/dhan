const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

function parseDateParts(value) {
  if (!value) return null
  const iso = String(value)
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso)
  if (!match) return null
  return { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) }
}

export function dateKey(value) {
  const parts = parseDateParts(value)
  return parts ? `${parts.year}-${String(parts.month).padStart(2, '0')}-${String(parts.day).padStart(2, '0')}` : String(value)
}

export function formatDate(value) {
  const parts = parseDateParts(value)
  if (!parts) return ''
  return `${parts.day} ${MONTHS[parts.month - 1]} ${parts.year}`
}

export function formatMoney(amount, currency = 'INR') {
  const value = Number(amount)
  if (!Number.isFinite(value)) return ''
  return new Intl.NumberFormat('en-IN', { style: 'currency', currency }).format(value)
}
