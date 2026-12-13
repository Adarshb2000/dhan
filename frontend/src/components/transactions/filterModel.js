// Transaction filters: URL <-> filters, quick date ranges and the removable chips (Phase 22.15).
// All dates are plain 'YYYY-MM-DD' calendar days of the Indian calendar. Nothing here goes through toISOString,
// so a local date never drifts a day through UTC.

export const SIMPLE_KEYS = ['date_from', 'date_to', 'type', 'amount_min', 'amount_max', 'account_id', 'category_id', 'status']
const TYPES = ['expense', 'income', 'transfer']
const STATUSES = ['confirmed', 'pending_review', 'discarded']
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

export const DATE_INCOMPLETE = 'Enter the full date, or clear it'
export const DATE_ORDER = 'To is before From'

function isRealDate(value) {
  if (!DATE_RE.test(value)) return false
  const [y, m, d] = value.split('-').map(Number)
  const probe = new Date(Date.UTC(y, m - 1, d))
  return probe.getUTCFullYear() === y && probe.getUTCMonth() === m - 1 && probe.getUTCDate() === d
}

/** Filters from the URL: only known keys with sane values; anything else is ignored. */
export function filtersFromParams(params) {
  const out = {}
  for (const key of ['date_from', 'date_to']) {
    const v = params.get(key)
    if (v && isRealDate(v)) out[key] = v
  }
  const type = params.get('type')
  if (TYPES.includes(type)) out.type = type
  const status = params.get('status')
  if (STATUSES.includes(status)) out.status = status
  for (const key of ['amount_min', 'amount_max']) {
    const v = params.get(key)
    if (v && Number.isFinite(Number(v)) && Number(v) >= 0) out[key] = v
  }
  for (const key of ['account_id', 'category_id']) {
    const v = params.get(key)
    if (v) out[key] = v
  }
  const tags = (params.get('tag_ids') || '').split(',').filter(Boolean)
  if (tags.length) out.tag_ids = tags
  if (params.get('sort_by') === 'amount') out.sort_by = 'amount'
  if (params.get('sort_dir') === 'asc') out.sort_dir = 'asc'
  return out
}

/** Write the filters into the params (every filter key replaced, other params such as `new` kept). */
export function paramsWithFilters(current, filters) {
  const next = new URLSearchParams(current)
  for (const key of [...SIMPLE_KEYS, 'tag_ids', 'sort_by', 'sort_dir']) next.delete(key)
  for (const key of SIMPLE_KEYS) if (filters[key]) next.set(key, filters[key])
  if (filters.tag_ids?.length) next.set('tag_ids', filters.tag_ids.join(','))
  if (filters.sort_by && filters.sort_by !== 'date') next.set('sort_by', filters.sort_by)
  if (filters.sort_dir && filters.sort_dir !== 'desc') next.set('sort_dir', filters.sort_dir)
  return next
}

const pad = (n) => String(n).padStart(2, '0')
const fmt = (y, m, d) => `${y}-${pad(m)}-${pad(d)}` // m is 1-12

/** Today's calendar date in India, as [year, month 1-12, day]. */
export function todayIST(now = new Date()) {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(now)
  const get = (type) => Number(parts.find((p) => p.type === type).value)
  return [get('year'), get('month'), get('day')]
}

function addDays([y, m, d], days) {
  const t = new Date(Date.UTC(y, m - 1, d + days))
  return [t.getUTCFullYear(), t.getUTCMonth() + 1, t.getUTCDate()]
}

function monthRange(y, m) {
  const last = new Date(Date.UTC(y, m, 0)).getUTCDate() // day 0 of the next month = last day of this one
  return { date_from: fmt(y, m, 1), date_to: fmt(y, m, last) }
}

export const QUICK_RANGES = ['This month', 'Last month', 'Last 30 days', 'This year', 'All time']

/** The two dates of a quick range ('All time' clears both). */
export function quickRange(label, today = todayIST()) {
  const [y, m] = today
  switch (label) {
    case 'This month':
      return monthRange(y, m)
    case 'Last month':
      return m === 1 ? monthRange(y - 1, 12) : monthRange(y, m - 1)
    case 'Last 30 days': {
      const [fy, fm, fd] = addDays(today, -29)
      return { date_from: fmt(fy, fm, fd), date_to: fmt(...today) }
    }
    case 'This year':
      return { date_from: fmt(y, 1, 1), date_to: fmt(y, 12, 31) }
    default:
      return { date_from: '', date_to: '' }
  }
}

/** The inline errors of a draft: { date_from?, date_to? }. `partial` says which boxes are half filled. */
export function dateErrors(draft, partial = {}) {
  const errors = {}
  if (partial.date_from) errors.date_from = DATE_INCOMPLETE
  if (partial.date_to) errors.date_to = DATE_INCOMPLETE
  if (!errors.date_from && !errors.date_to && draft.date_from && draft.date_to && draft.date_from > draft.date_to) {
    errors.date_to = DATE_ORDER
  }
  return errors
}

function day(value, withYear) {
  const [y, m, d] = value.split('-').map(Number)
  return `${d} ${MONTHS[m - 1]}${withYear ? ` ${y}` : ''}`
}

export function rangeLabel(from, to) {
  if (from && to) {
    const sameYear = from.slice(0, 4) === to.slice(0, 4)
    return `${day(from, !sameYear)} – ${day(to, true)}`
  }
  return from ? `From ${day(from, true)}` : `Up to ${day(to, true)}`
}

const TYPE_LABELS = { expense: 'Expense', income: 'Income', transfer: 'Transfer' }
const STATUS_LABELS = { confirmed: 'Confirmed', pending_review: 'Pending review', discarded: 'Discarded' }

/** One chip per applied filter: { id, label, remove: keys to clear }. */
export function filterChips(filters, { accounts = [], categories = [], tags = [] } = {}) {
  const chips = []
  if (filters.date_from || filters.date_to) {
    chips.push({ id: 'dates', label: rangeLabel(filters.date_from, filters.date_to), keys: ['date_from', 'date_to'] })
  }
  if (filters.type) chips.push({ id: 'type', label: TYPE_LABELS[filters.type] || filters.type, keys: ['type'] })
  if (filters.status) chips.push({ id: 'status', label: STATUS_LABELS[filters.status] || filters.status, keys: ['status'] })
  if (filters.amount_min) chips.push({ id: 'amount_min', label: `Min ${filters.amount_min}`, keys: ['amount_min'] })
  if (filters.amount_max) chips.push({ id: 'amount_max', label: `Max ${filters.amount_max}`, keys: ['amount_max'] })
  if (filters.account_id) {
    chips.push({ id: 'account', label: accounts.find((a) => a.id === filters.account_id)?.name || 'Account', keys: ['account_id'] })
  }
  if (filters.category_id) {
    chips.push({ id: 'category', label: categories.find((c) => c.id === filters.category_id)?.name || 'Category', keys: ['category_id'] })
  }
  for (const id of filters.tag_ids || []) {
    chips.push({ id: `tag:${id}`, label: `#${tags.find((t) => t.id === id)?.name || 'tag'}`, tag: id })
  }
  return chips
}

export function withoutChip(filters, chip) {
  const next = { ...filters }
  for (const key of chip.keys || []) delete next[key]
  if (chip.tag) next.tag_ids = (filters.tag_ids || []).filter((id) => id !== chip.tag)
  if (next.tag_ids && next.tag_ids.length === 0) delete next.tag_ids
  return next
}
