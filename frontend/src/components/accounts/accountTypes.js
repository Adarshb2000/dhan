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

// A deposit whose funding debit still waits in Review has a 0 balance: show what was deposited instead, with
// "Debit waiting in Review" under it. Used by the account card and the detail hero.
export function fundingWait(account) {
  const deposit = account?.deposit
  return deposit?.funding_pending && deposit.principal ? deposit.principal : null
}

export const WAITING_TEXT = 'Debit waiting in Review'

// Accounts page sections, in order. A type that is in none of them lands in "Other".
export const ACCOUNT_SECTIONS = [
  { id: 'bank', label: 'Bank accounts', types: ['bank'] },
  { id: 'credit_card', label: 'Credit cards', types: ['credit_card'] },
  { id: 'wallet', label: 'Wallets and cash', types: ['wallet', 'cash'] },
  { id: 'deposit', label: 'Fixed deposits', types: ['deposit'] },
  { id: 'brokerage', label: 'Brokerage', types: ['brokerage'] },
  { id: 'splits', label: 'Splits', types: ['splits'] },
]

export function groupAccounts(accounts) {
  const sections = ACCOUNT_SECTIONS.map((s) => ({ ...s, accounts: [] }))
  const other = { id: 'other', label: 'Other', types: [], accounts: [] }
  for (const account of accounts) {
    const section = sections.find((s) => s.types.includes(account.type)) || other
    section.accounts.push(account)
  }
  return [...sections, other].filter((s) => s.accounts.length > 0)
}
