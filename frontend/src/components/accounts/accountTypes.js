export const ACCOUNT_TYPES = [
  { value: 'bank', label: 'Bank', glyph: '◧' },
  { value: 'credit_card', label: 'Credit card', glyph: '▤' },
  { value: 'wallet', label: 'Wallet', glyph: '◫' },
  { value: 'cash', label: 'Cash', glyph: '₹' },
  { value: 'brokerage', label: 'Brokerage', glyph: '↗' },
]

const META = {
  bank: { label: 'Bank', glyph: '◧' },
  credit_card: { label: 'Credit card', glyph: '▤' },
  wallet: { label: 'Wallet', glyph: '◫' },
  cash: { label: 'Cash', glyph: '₹' },
  brokerage: { label: 'Brokerage', glyph: '↗' },
}

export function accountTypeMeta(type) {
  return META[type] || { label: type || 'Account', glyph: '?' }
}
