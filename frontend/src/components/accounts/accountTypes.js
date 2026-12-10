export const ACCOUNT_TYPES = [
  { value: 'bank', label: 'Bank', glyph: '◧' },
  { value: 'credit_card', label: 'Credit card', glyph: '▤' },
  { value: 'wallet', label: 'Wallet', glyph: '◫' },
  { value: 'cash', label: 'Cash', glyph: '₹' },
  { value: 'brokerage', label: 'Brokerage', glyph: '↗' },
  { value: 'deposit', label: 'Fixed deposit', glyph: '◔' },
]

const META = {
  bank: { label: 'Bank', glyph: '◧' },
  credit_card: { label: 'Credit card', glyph: '▤' },
  wallet: { label: 'Wallet', glyph: '◫' },
  cash: { label: 'Cash', glyph: '₹' },
  brokerage: { label: 'Brokerage', glyph: '↗' },
  deposit: { label: 'Fixed deposit', glyph: '◔' },
}

export function accountTypeMeta(type) {
  return META[type] || { label: type || 'Account', glyph: '?' }
}

// "Matures in 12 days", "Matures tomorrow", "Matured 3 days ago": the line under a deposit (days come from the
// server, in Indian days).
export function maturesText(deposit) {
  if (!deposit) return null
  if (deposit.status === 'matured') return 'Paid out'
  if (deposit.status === 'closed') return 'Closed'
  if (deposit.status === 'awaiting_source') return 'Waiting for the bank debit that paid for it'
  const days = deposit.matures_in_days
  if (deposit.status !== 'open' || days === null || days === undefined) return null
  if (days > 1) return `Matures in ${days} days`
  if (days === 1) return 'Matures tomorrow'
  if (days === 0) return 'Matures today'
  return `Matured ${-days} day${days === -1 ? '' : 's'} ago`
}
