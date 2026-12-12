import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getAiStatus, listAiTasks, notStatementTask, reprocessAiTask, retryAiTask, sendAiTaskToReview, undoDuplicateTask, undoTransferTask } from '../api/ai.js'
import { restoreReceiptExpense } from '../api/deposits.js'
import EmptyState from '../components/ui/EmptyState.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { formatWhen } from '../mail/format.js'
import { formatDate } from '../utils/format.js'
import { formatMoney } from '../utils/money.js'
import './Processing.css'

const POLL_MS = 5000
const STALE_SECONDS = 600

const FILTERS = [
  { id: 'all', label: 'All' },
  { id: 'working', label: 'Working' },
  { id: 'done', label: 'Done' },
  { id: 'needs', label: 'Needs you' },
  { id: 'failed', label: 'Failed' },
]

export function groupOf(task) {
  if (task.status === 'queued' || task.status === 'processing') return 'working'
  if (task.outcome === 'failed') return 'failed'
  if (task.outcome === 'review' || task.outcome === 'needs_password') return 'needs'
  return 'done'
}

const ICONS = {
  sms: 'M4 5h16v11H8l-4 4V5z',
  email: 'M3 6h18v12H3zM3 7l9 6 9-6',
  receipt: 'M6 3h12v18l-3-2-3 2-3-2-3 2zM9 8h6M9 12h6',
}

function TypeIcon({ type }) {
  return (
    <span className="processing-row__icon" role="img" aria-label={type === 'sms' ? 'SMS' : type === 'email' ? 'Email' : type === 'statement_page' ? 'Statement' : 'Receipt'}>
      <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true">
        <path d={ICONS[type] || ICONS.receipt} />
      </svg>
    </span>
  )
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
      return { text: task.reason || 'Same as an existing transaction', tone: 'ok' }
    case 'deposit':
      return { text: task.reason || 'Fixed deposit', tone: 'ok' }
    case 'review':
      return { text: task.reason ? `In Review: ${task.reason}` : 'In Review', tone: 'attention' }
    case 'merged':
      return { text: 'Matched an existing transaction', tone: 'ok' }
    case 'needs_password':
      return { text: 'Needs a password', tone: 'attention' }
    case 'statement':
      return { text: 'Read for a bank statement import', tone: 'ok' }
    case 'receipts':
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

function linkFor(task) {
  if (task.outcome === 'info') {
    if (task.parsed_result?.unlinked_reason === 'card_statement_notice') return '/sync'
    if (task.parsed_result?.unlinked_reason === 'holdings_statement') return '/portfolio'
    return null
  }
  if (task.outcome === 'none' && task.parsed_result?.not_receipt === 'card_statement') return '/sync'
  if (task.outcome === 'statement' && task.parsed_result?.import_id) return `/upload/statement/${task.parsed_result.import_id}`
  if (task.outcome === 'review' || task.outcome === 'needs_password') return '/review'
  if (task.outcome === 'deposit' && task.parsed_result?.deposit?.account_id) return `/accounts/${task.parsed_result.deposit.account_id}`
  if ((task.outcome === 'transaction' || task.outcome === 'merged' || task.outcome === 'duplicate') && task.transaction_id) {
    return `/transactions/${task.transaction_id}`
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

// What was read from a finished item. Parsed fields only: the server never sends the message itself.
function Details({ task, id, shownText }) {
  const details = task.details || {}
  const deposit = depositRows(details.deposit)
  const rows = [...DETAIL_LABELS.filter(([key]) => details[key] != null && details[key] !== '').map(([key, label]) => [label, detailValue(key, details[key], details), key]), ...deposit]
  // The collapsed row already says the reason: repeat it only when it is not there.
  const why = details.reason && !shownText.includes(details.reason) ? details.reason : null
  return (
    <div id={id} className="processing-row__read">
      {why && <p className="processing-row__why">{why}</p>}
      {rows.length > 0 ? (
        <dl className="processing-row__fields">
          {rows.map(([label, value]) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      ) : (
        <p className="processing-row__why">Nothing could be read from it.</p>
      )}
    </div>
  )
}

function Row({ task, onRetry, onAction, busy }) {
  const [open, setOpen] = useState(false)
  const state = describe(task)
  const to = linkFor(task)
  const canExpand = Boolean(task.details)
  const detailsId = `processing-details-${task.id}`
  const actions = task.actions || []
  const retry =
    task.outcome === 'failed' ? (
      <button type="button" className="btn btn-secondary" disabled={busy}
        aria-label={`Retry ${task.summary}`}
        onClick={() => onRetry(task.id)}
      >
        Retry
      </button>
    ) : null
  const inner = (
    <>
      <TypeIcon type={task.type} />
      <div className="processing-row__body">
        <p className="processing-row__summary">{task.summary}</p>
        <p className="processing-row__meta">{formatWhen(task.created_at)}</p>
        <p className={`processing-row__state processing-row__state--${state.tone}`}>{state.text}</p>
        {state.details && (
          <details className="processing-row__details">
            <summary>Details</summary>
            <p>{state.details}</p>
          </details>
        )}
      </div>
    </>
  )
  // The summary is the one-tap link when there is somewhere to go; buttons are siblings, never inside it.
  const head =
    to && !state.details ? (
      <Link to={to} className="processing-row__link">
        {inner}
      </Link>
    ) : (
      <div className="processing-row__link">{inner}</div>
    )
  return (
    <li className="processing-row processing-row--stack card">
      <div className="processing-row__top">
        {head}
        {retry}
      </div>
      {canExpand && (
        <button
          type="button"
          className="btn btn-secondary processing-row__toggle"
          aria-expanded={open}
          aria-controls={detailsId}
          aria-label={`${open ? 'Hide' : 'Show'} what was read from ${task.summary}`}
          onClick={() => setOpen((v) => !v)}
        >
          {open ? 'Hide what was read' : 'What was read'}
        </button>
      )}
      {open && <Details task={task} id={detailsId} shownText={state.text} />}
      {open && actions.length > 0 && (
        <div className="processing-row__actions">
          {actions.includes('to_review') && (
            <button type="button" className="btn btn-secondary" disabled={busy}
              aria-label={`Send ${task.summary} to Review`}
              onClick={() => onAction('to_review', task)}
            >
              Send to Review
            </button>
          )}
          {actions.includes('undo_duplicate') && (
            <button type="button" className="btn btn-secondary" disabled={busy}
              aria-label={`Keep ${task.summary} as its own transaction`}
              onClick={() => onAction('undo_duplicate', task)}
            >
              Not the same, keep both
            </button>
          )}
          {actions.includes('undo_transfer') && (
            <button type="button" className="btn btn-secondary" disabled={busy}
              aria-label={`Undo the transfer ${task.summary} was paired into`}
              onClick={() => onAction('undo_transfer', task)}
            >
              Undo the transfer
            </button>
          )}
          {actions.includes('restore_expense') && (
            <button type="button" className="btn btn-secondary" disabled={busy}
              aria-label={`Bring back the receipt expense that ${task.summary} was set aside from`}
              onClick={() => onAction('restore_expense', task)}
            >
              Bring back the expense
            </button>
          )}
          {actions.includes('not_statement') && (
            <button type="button" className="btn btn-secondary" disabled={busy}
              aria-label={task.type === 'receipt' ? `Not a statement: read ${task.summary} as a receipt` : `Not a statement: book ${task.summary}`}
              onClick={() => onAction('not_statement', task)}
            >
              {task.type === 'receipt' ? 'Not a statement: read it as a receipt' : 'Not a statement: book it'}
            </button>
          )}
          {actions.includes('reprocess') && (
            <button type="button" className="btn btn-secondary" disabled={busy}
              aria-label={`Process ${task.summary} again`}
              onClick={() => onAction('reprocess', task)}
            >
              Process again
            </button>
          )}
          {actions.includes('add_account') && task.add_account_last_four && (
            <Link className="btn btn-secondary" to={`/accounts?last_four=${encodeURIComponent(task.add_account_last_four)}`}>
              Add account ending {task.add_account_last_four}
            </Link>
          )}
        </div>
      )}
    </li>
  )
}

export default function Processing() {
  const toast = useToast()
  const [tasks, setTasks] = useState(null)
  const [status, setStatus] = useState(null)
  const [filter, setFilter] = useState('all')
  const [error, setError] = useState('')
  const [retrying, setRetrying] = useState(null)
  const timer = useRef(null)
  const alive = useRef(true)

  // One load at a time; a newer request aborts the one still in flight.
  const inFlight = useRef(null)

  const load = useCallback(async (signal) => {
    inFlight.current?.abort()
    const ctl = new AbortController()
    inFlight.current = ctl
    const onAbort = () => ctl.abort()
    signal?.addEventListener('abort', onAbort)
    try {
      const [list, st] = await Promise.all([
        listAiTasks({ signal: ctl.signal }),
        getAiStatus({ signal: ctl.signal }),
      ])
      if (ctl.signal.aborted) return
      setTasks(list)
      setStatus(st)
      setError('')
    } catch {
      if (!ctl.signal.aborted) setError('Could not load processing status.')
    } finally {
      signal?.removeEventListener('abort', onAbort)
      if (inFlight.current === ctl) inFlight.current = null
    }
  }, [])

  const working = tasks ? tasks.some((t) => t.status === 'queued' || t.status === 'processing') : false

  // First load, and abort whatever is in flight on unmount.
  useEffect(() => {
    load()
    return () => inFlight.current?.abort()
  }, [load])

  // Poll every 5 s while something is waiting or being read; never while the tab is hidden.
  useEffect(() => {
    if (!working) return undefined
    const ctl = new AbortController()
    let timer = null
    function schedule() {
      clearTimeout(timer)
      if (ctl.signal.aborted || document.visibilityState === 'hidden') return
      timer = setTimeout(async () => {
        await load(ctl.signal)
        schedule()
      }, POLL_MS)
    }
    function onVisibility() {
      if (ctl.signal.aborted) return
      if (document.visibilityState === 'visible') {
        clearTimeout(timer)
        load(ctl.signal).then(schedule)
      } else {
        clearTimeout(timer)
        inFlight.current?.abort()
      }
    }
    schedule()
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      ctl.abort()
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [working, load])

  async function handleAction(kind, task) {
    setRetrying(task.id)
    try {
      const call = { to_review: sendAiTaskToReview, undo_duplicate: undoDuplicateTask, undo_transfer: undoTransferTask, restore_expense: restoreReceiptExpense, not_statement: notStatementTask }[kind] || reprocessAiTask
      let next = await call(task.id)
      if (kind === 'restore_expense') next = (await listAiTasks({ limit: 100 })).find((t) => t.id === task.id) || task
      setTasks((list) => list.map((t) => (t.id === task.id ? next : t)))
      getAiStatus().then(setStatus).catch(() => {})
      toast.success({
        to_review: 'Sent to Review',
        undo_duplicate: 'Kept as its own transaction, check it in Review',
        undo_transfer: 'Separated from the transfer, check it in Review',
        restore_expense: 'The expense is back, check it in Review',
        not_statement: task.type === 'receipt' ? 'Queued again as a receipt' : next.outcome === 'review' ? 'Sent to Review' : 'Booked',
      }[kind] || 'Queued again')
    } catch (err) {
      toast.fromError(err, 'Could not do that.')
    } finally {
      setRetrying(null)
    }
  }

  async function handleRetry(id) {
    setRetrying(id)
    try {
      const next = await retryAiTask(id)
      setTasks((list) => list.map((t) => (t.id === id ? next : t)))
      getAiStatus().then(setStatus).catch(() => {})
    } catch (err) {
      toast.fromError(err, 'Could not retry.')
    } finally {
      setRetrying(null)
    }
  }

  const shown = tasks ? tasks.filter((t) => filter === 'all' || groupOf(t) === filter) : []
  const stuck =
    status && status.oldest_queued_age_seconds > STALE_SECONDS && status.models_healthy === false

  return (
    <div className="page-container page-container--wide">
      <h1 className="page-title">Processing</h1>

      {stuck && (
        <p className="processing-banner" role="status">
          The local model is not running yet. It may still be downloading. On the server:{' '}
          <code>docker compose ps</code>.
        </p>
      )}

      <div className="processing-chips">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            aria-pressed={filter === f.id}
            className="chip"
            title={f.label}
            onClick={() => setFilter(f.id)}
          >
            {f.label}
          </button>
        ))}
      </div>

      {error && (
        <p role="alert" className="upload-error">
          {error}
        </p>
      )}
      {tasks === null && !error && <Skeleton count={4} />}
      {tasks !== null && shown.length === 0 && (
        <EmptyState
          title={filter === 'all' ? 'Nothing sent in yet' : 'Nothing here'}
          hint={filter === 'all' ? 'SMS, emails and receipts you send in show up here.' : 'No items match this filter.'}
        />
      )}
      {shown.length > 0 && (
        <ul className="processing-list">
          {shown.map((t) => (
            <Row key={t.id} task={t} onRetry={handleRetry} onAction={handleAction} busy={retrying === t.id} />
          ))}
        </ul>
      )}
    </div>
  )
}
