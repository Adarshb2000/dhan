import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'

// The six stages of the pipeline, in the order work flows through them. Colours are theme tokens (see Processing.css).
export const STAGES = [
  { id: 'waiting', label: 'Waiting', hint: 'Queued for the model' },
  { id: 'reading', label: 'Reading', hint: 'The model is reading it now' },
  { id: 'booked', label: 'Booked', hint: 'Became a transaction' },
  { id: 'review', label: 'In Review', hint: 'Needs a look from you' },
  { id: 'aside', label: 'Set aside', hint: 'Duplicates, statements, information only' },
  { id: 'failed', label: 'Failed', hint: 'Could not be read' },
]

export const STAGE_LABEL = Object.fromEntries(STAGES.map((s) => [s.id, s.label]))

// The order of a progress bar: what is finished first, what is still to do last.
export const BAR_ORDER = ['booked', 'review', 'aside', 'failed', 'reading', 'waiting']

const OUTCOME_STAGE = { transaction: 'booked', receipts: 'booked', review: 'review', needs_password: 'review', failed: 'failed' }

export function stageOf(task) {
  if (task.status === 'queued') return 'waiting'
  if (task.status === 'processing') return 'reading'
  return OUTCOME_STAGE[task.outcome] || 'aside'
}

const DAY = new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short', timeZone: 'Asia/Kolkata' })

function dayLabel(iso) {
  // iso is an IST calendar day (YYYY-MM-DD); format it as the day itself, whatever the browser's zone is.
  const [y, m, d] = iso.split('-').map(Number)
  return DAY.format(new Date(Date.UTC(y, m - 1, d, 6)))
}

const KIND_NAME = { mail: 'Mail', sms: 'SMS', upload: 'Uploads' }

export function batchTitle(batch) {
  if (batch.kind === 'mail_import') return 'Mail import'
  if (batch.kind === 'statement') return batch.label || 'Bank statement'
  return `${KIND_NAME[batch.kind] || 'Other'}, ${batch.day ? dayLabel(batch.day) : 'today'}`
}

export function batchKicker(batch) {
  if (batch.kind === 'mail_import') return 'Imported mail'
  if (batch.kind === 'statement') return 'Statement import'
  return 'Live'
}

export function doneCount(batch) {
  const c = batch.counts
  return batch.total - c.waiting - c.reading
}

// "about 4 min left" from the pace so far, or null when there is not enough to go on yet.
// Only an import has a size that is known up front; a day of live mail has no end to estimate.
export function timeLeft(batch, nowMs) {
  if (batch.kind !== 'mail_import' && batch.kind !== 'statement') return null
  const c = batch.counts
  const remaining = c.waiting + c.reading
  if (remaining === 0 || !batch.first_done_at) return null
  const done = doneCount(batch)
  const elapsed = (nowMs - new Date(batch.first_done_at).getTime()) / 1000
  if (done < 3 || elapsed < 5) return null
  const seconds = remaining / (done / elapsed)
  if (!Number.isFinite(seconds)) return null
  if (seconds < 60) return 'under a minute left'
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `about ${minutes} min left`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return `about ${hours} h${rest ? ` ${rest} min` : ''} left`
}

export function describe(task) {
  if (task.status === 'queued') {
    // A receipt or scanned statement page takes two turns: the OCR model reads it, then the text model structures it.
    const what = task.type === 'receipt' ? 'the receipt' : 'the page'
    if (task.stage === 'ocr') return { text: `Waiting to read ${what}`, tone: 'plain' }
    if (task.stage === 'text') return { text: 'Read, waiting for the text model', tone: 'plain' }
    return { text: 'Waiting', tone: 'plain' }
  }
  if (task.status === 'processing') return { text: 'Reading…', tone: 'plain' }
  const parsed = task.parsed_result || {}
  switch (task.outcome) {
    case 'transaction': {
      const amount = parsed.amount ?? parsed.total_amount
      const who = parsed.merchant || parsed.store_name
      const money = amount ? formatMoney(amount, parsed.currency || 'INR') : ''
      return { text: `Added${money || who ? ': ' : ''}${money}${who ? ` at ${who}` : ''}`, tone: 'ok' }
    }
    case 'duplicate':
      return { text: task.reason || 'Same as an existing transaction', tone: 'plain' }
    case 'deposit':
      return { text: task.reason || 'Fixed deposit', tone: 'plain' }
    case 'review':
      return { text: task.reason ? `In Review: ${task.reason}` : 'In Review', tone: 'attention' }
    case 'merged':
      return { text: 'Matched an existing transaction', tone: 'plain' }
    case 'needs_password':
      return { text: 'Needs a password', tone: 'attention' }
    case 'statement':
      return { text: 'Read for a bank statement import', tone: 'plain' }
    case 'receipts':
      if (parsed.order_state && task.reason) return { text: task.reason, tone: 'plain' }
      return { text: 'Attachments sent as receipts', tone: 'plain' }
    case 'dismissed':
      return { text: task.reason || 'Dismissed in Review', tone: 'plain' }
    case 'info':
      return { text: task.reason || 'Nothing to decide here', tone: 'plain' }
    case 'none':
      if (parsed.not_receipt === 'card_statement') return { text: task.reason || 'A card statement, not a purchase: import it under Statements', tone: 'plain' }
      return { text: task.reason ? `No transaction: ${task.reason}` : 'No transaction found', tone: 'plain' }
    case 'failed':
      return { text: `Failed: ${task.reason || 'Could not read it.'}`, tone: 'error', details: task.error_message }
    default:
      return { text: 'Done', tone: 'plain' }
  }
}

// Where the item's own page is: the transaction, the Review item, the statement import, the account of a deposit.
export function linkFor(task) {
  if (task.outcome === 'info') {
    if (task.parsed_result?.unlinked_reason === 'card_statement_notice') return { to: '/sync', label: 'Open Sync data' }
    if (task.parsed_result?.unlinked_reason === 'upcoming_debit_notice') return null
    if (['holdings_statement', 'contract_note'].includes(task.parsed_result?.unlinked_reason)) return { to: '/portfolio', label: 'Open Portfolio' }
    return null
  }
  if (task.outcome === 'none' && task.parsed_result?.not_receipt === 'card_statement') return { to: '/sync', label: 'Open Sync data' }
  if (task.outcome === 'statement' && task.parsed_result?.import_id) return { to: `/upload/statement/${task.parsed_result.import_id}`, label: 'Open the statement import' }
  if (task.outcome === 'review' || task.outcome === 'needs_password') return { to: '/review', label: 'Open in Review' }
  if (task.outcome === 'deposit' && task.parsed_result?.deposit?.account_id) return { to: `/accounts/${task.parsed_result.deposit.account_id}`, label: 'Open the deposit account' }
  if ((task.outcome === 'transaction' || task.outcome === 'merged' || task.outcome === 'duplicate') && task.transaction_id) {
    return { to: `/transactions/${task.transaction_id}`, label: 'Open the transaction' }
  }
  return null
}

const DETAIL_LABELS = [
  ['amount', 'Amount'],
  ['type', 'Type'],
  ['last_four', 'Last four'],
  ['merchant', 'Merchant'],
  ['date', 'Date'],
  ['time', 'Time'],
  ['payment', 'Paid with'],
  ['reference', 'Reference'],
  ['source', 'Read by'],
  ['confidence', 'Confidence'],
]

const SOURCE_NAMES = { regex: 'Rule', llm: 'Model', rule: 'Rule' }

function detailValue(key, value, details) {
  if (key === 'amount') return formatMoney(value, details.currency || 'INR')
  if (key === 'source') return SOURCE_NAMES[value] || value
  if (key === 'confidence') return `${Math.round(Number(value) * 100)}%`
  if (key === 'date') return formatDate(value) || String(value)
  if (key === 'time') return `${String(value).slice(0, details.time_precision === 'second' ? 8 : 5)} IST${details.time_precision === 'second' ? ', to the second' : ', to the minute'}`
  return String(value)
}

const DEPOSIT_STATE = {
  review: 'Waiting in Review',
  awaiting_source: 'Waiting for the bank debit',
  open: 'Open',
  matured: 'Paid out',
  closed: 'Closed',
  renewed: 'Applied as a renewal',
  duplicate: 'Same as a deposit already added',
}

// The fixed deposit an advice made (Phase 19.2): what was read, as label and value pairs.
function depositRows(deposit) {
  if (!deposit) return []
  const cur = deposit.currency || 'INR'
  const rows = []
  if (deposit.principal) rows.push(['Deposit amount', formatMoney(deposit.principal, cur)])
  if (deposit.start_date) rows.push(['Start date', formatDate(deposit.start_date)])
  if (deposit.maturity_date) rows.push(['Maturity date', formatDate(deposit.maturity_date)])
  if (deposit.maturity_amount) rows.push(['Maturity amount', formatMoney(deposit.maturity_amount, cur)])
  if (deposit.rate) rows.push(['Interest rate', `${Number(deposit.rate)}% a year`])
  if (deposit.state) rows.push(['Status', DEPOSIT_STATE[deposit.state] || deposit.state])
  return rows
}

const CATEGORY_SOURCES = {
  llm: 'picked by the model',
  history: 'from your earlier entries',
  rule: 'by a rule',
  fallback: 'the default for this kind',
  manual: 'set by you',
  broker_transfer: 'a transfer to your broker',
}

// What was read from a finished item, as [label, value] pairs. Parsed fields only: the server never sends the message.
export function readRows(task) {
  const details = task.details || {}
  const rows = DETAIL_LABELS.filter(([key]) => details[key] != null && details[key] !== '').map(([key, label]) => [label, detailValue(key, details[key], details)])
  rows.push(...depositRows(details.deposit))
  const panel = task.panel || {}
  if (panel.account) rows.push(['Account', panel.account])
  if (panel.category) rows.push(['Category', panel.category])
  if (panel.category && panel.category_source) rows.push(['Category chosen', CATEGORY_SOURCES[panel.category_source] || panel.category_source])
  return rows
}
