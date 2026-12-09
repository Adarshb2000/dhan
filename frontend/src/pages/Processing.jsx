import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getAiStatus, listAiTasks, retryAiTask } from '../api/ai.js'
import EmptyState from '../components/ui/EmptyState.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { formatWhen } from '../mail/format.js'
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
    case 'review':
      return { text: 'In Review', tone: 'attention' }
    case 'merged':
      return { text: 'Matched an existing transaction', tone: 'ok' }
    case 'needs_password':
      return { text: 'Needs a password', tone: 'attention' }
    case 'statement':
      return { text: 'Read for a bank statement import', tone: 'ok' }
    case 'receipts':
      return { text: 'Attachments sent as receipts', tone: 'plain' }
    case 'dismissed':
      return { text: 'Dismissed in Review', tone: 'plain' }
    case 'none':
      return { text: 'No transaction found', tone: 'plain' }
    case 'failed':
      return { text: `Failed: ${task.reason || 'Could not read it.'}`, tone: 'error', details: task.error_message }
    default:
      return { text: 'Done', tone: 'plain' }
  }
}

function linkFor(task) {
  if (task.outcome === 'statement' && task.parsed_result?.import_id) return `/upload/statement/${task.parsed_result.import_id}`
  if (task.outcome === 'review' || task.outcome === 'needs_password') return '/review'
  if ((task.outcome === 'transaction' || task.outcome === 'merged') && task.transaction_id) {
    return `/transactions/${task.transaction_id}`
  }
  return null
}

function Row({ task, onRetry, busy }) {
  const state = describe(task)
  const to = linkFor(task)
  const body = (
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
  const retry =
    task.outcome === 'failed' ? (
      <button type="button" className="btn btn-ghost" disabled={busy}
        aria-label={`Retry ${task.summary}`}
        onClick={() => onRetry(task.id)}
      >
        Retry
      </button>
    ) : null
  // A retry button must not sit inside a link.
  if (to && !retry) {
    return (
      <li>
        <Link to={to} className="processing-row glass">
          {body}
        </Link>
      </li>
    )
  }
  return (
    <li className="processing-row glass">
      {body}
      {retry}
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
    <div className="page-container">
      <h1 className="section-title">Processing</h1>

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
            className={`processing-chip${filter === f.id ? ' processing-chip--active' : ''}`}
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
            <Row key={t.id} task={t} onRetry={handleRetry} busy={retrying === t.id} />
          ))}
        </ul>
      )}
    </div>
  )
}
