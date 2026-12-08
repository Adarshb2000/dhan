import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useAuth } from '../../context/AuthContext.jsx'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import ReviewEditForm from './ReviewEditForm.jsx'

const SOURCE_LABEL = { sms: 'SMS', email: 'Email', receipt: 'Receipt', statement: 'Statement' }

export function confidenceBand(confidence) {
  // No confidence at all (a manual or statement row) is not "0%": show no badge.
  if (confidence === null || confidence === undefined || confidence === '') return null
  const value = Number(confidence)
  if (!Number.isFinite(value)) return null
  if (value >= 0.97) return { tone: 'green', label: `${Math.round(value * 100)}%` }
  if (value >= 0.9) return { tone: 'amber', label: `${Math.round(value * 100)}%` }
  return { tone: 'red', label: `${Math.round(value * 100)}% · low confidence` }
}

export function SourceBadge({ source }) {
  return source ? <span className="review-badge-source">{SOURCE_LABEL[source] || source}</span> : null
}

export function Confidence({ confidence }) {
  const band = confidenceBand(confidence)
  return band ? <span className={`review-conf review-conf--${band.tone}`}>{band.label}</span> : null
}

function TargetSummary({ tx }) {
  if (!tx) return null
  return (
    <div className="review-card__target">
      <strong>{tx.description}</strong>
      <span>
        {formatMoney(tx.total_amount, tx.currency)} · {formatDate(tx.date)} · {tx.account_name || 'No account'}
      </span>
      <span>{tx.components.map((c) => c.category_name).filter(Boolean).join(', ')}</span>
    </div>
  )
}

function CreateForm({ item, accounts: allAccounts, onCreate, onCancel }) {
  // The Splits account is never a user-chosen leg: not offered, never preselected.
  const accounts = allAccounts.filter((a) => a.type !== 'splits')
  const needsAmount = !item.amount
  const needsType = item.source !== 'receipt' && item.parsed?.type !== 'debit' && item.parsed?.type !== 'credit'
  const [accountId, setAccountId] = useState(item.account_id || accounts[0]?.id || '')
  const [amount, setAmount] = useState(item.amount ? String(item.amount) : '')
  const [description, setDescription] = useState(item.description || '')
  const [date, setDate] = useState(item.date ? String(item.date).slice(0, 10) : '')
  const [type, setType] = useState('expense')

  function submit() {
    const overrides = {}
    if (amount) overrides.total_amount = amount
    if (description.trim()) overrides.description = description.trim()
    if (date) overrides.date = `${date}T00:00:00`
    if (needsType) overrides.type = type
    return onCreate(accountId, overrides)
  }

  return (
    <div className="review-card__create">
      <div className="form-field">
        <label htmlFor={`rc-acct-${item.id}`}>Account</label>
        <select id={`rc-acct-${item.id}`} value={accountId} onChange={(e) => setAccountId(e.target.value)}>
          {accounts.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name} ({a.currency})
            </option>
          ))}
        </select>
      </div>
      <div className="form-row">
        <div className="form-field">
          <label htmlFor={`rc-amt-${item.id}`}>Amount{needsAmount ? ' (required)' : ''}</label>
          <input
            id={`rc-amt-${item.id}`}
            type="number"
            step="0.01"
            min="0"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
          />
        </div>
        <div className="form-field">
          <label htmlFor={`rc-date-${item.id}`}>Date</label>
          <input id={`rc-date-${item.id}`} type="date" value={date} onChange={(e) => setDate(e.target.value)} />
        </div>
      </div>
      <div className="form-field">
        <label htmlFor={`rc-desc-${item.id}`}>Description</label>
        <input id={`rc-desc-${item.id}`} value={description} onChange={(e) => setDescription(e.target.value)} />
      </div>
      {needsType && (
        <div className="form-field">
          <label htmlFor={`rc-type-${item.id}`}>Type</label>
          <select id={`rc-type-${item.id}`} value={type} onChange={(e) => setType(e.target.value)}>
            <option value="expense">Expense</option>
            <option value="income">Income</option>
          </select>
        </div>
      )}
      <div className="review-card__actions">
        <button type="button" className="btn btn-ghost" onClick={onCancel}>
          Cancel
        </button>
        <button type="button" className="btn btn-primary" onClick={submit} disabled={!accountId || (needsAmount && !amount)}>
          Create
        </button>
      </div>
    </div>
  )
}

// onAct(fn, opts): page-level wrapper that runs the API call, removes the item
// (optimistically when opts.optimistic, rolling back on error), refreshes the
// badge and re-throws failures so this card can show them inline.
export default function ReviewCard({ item, accounts, categories, tags, error: serverError, onAct, onViewReceipt, onModeChange, onDirtyChange }) {
  const { user } = useAuth()
  const [mode, setMode] = useState(null) // 'edit' | 'create'
  useEffect(() => {
    onModeChange?.(mode !== null)
    return () => {
      onModeChange?.(false)
      onDirtyChange?.(false)
    }
  }, [mode]) // eslint-disable-line react-hooks/exhaustive-deps
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const currency = item.currency || user?.default_currency || 'INR'

  async function run(fn, opts) {
    setError('')
    setBusy(true)
    try {
      await onAct(item, fn, opts)
    } catch (err) {
      setError(err.response?.data?.detail || 'Action failed.')
      setBusy(false)
    }
  }

  const receiptTaskId = item.receipt_task_id
  // A locked investment PDF links to Portfolio; a locked receipt stays an ordinary unlinked item.
  const linksToPortfolio =
    item.reason === 'holdings_statement' ||
    item.reason === 'investment_document' ||
    (item.reason === 'pdf_locked' && Boolean(item.parsed?.investment_document))

  return (
    <article className="review-card glass animate-fade-in">
      <div className="review-card__head">
        <SourceBadge source={item.source} />
        <Confidence confidence={item.confidence} />
        {item.kind === 'unlinked' && item.reason && (
          <span className="review-card__notice">
            {item.reason === 'no_income_category'
              ? 'Needs an income category'
              : linksToPortfolio
                ? 'Investment document'
                : 'Needs an account'}
          </span>
        )}
      </div>

      <div className="review-card__main">
        <span className="review-card__title">{item.description || 'No description'}</span>
        <span className="review-card__amount">{item.amount != null ? formatMoney(item.amount, currency) : '—'}</span>
      </div>
      <div className="review-card__meta">
        <span>{item.date ? formatDate(item.date) : 'No date'}</span>
        <span>{item.account_name || 'No account'}</span>
        {item.categories.length > 0 && <span>{item.categories.join(', ')}</span>}
      </div>

      {item.kind === 'potential_match' && (
        <>
          <div className="review-card__notice">This may match an existing transaction</div>
          <TargetSummary tx={item.transaction} />
        </>
      )}
      {item.kind === 'unlinked' && <div className="review-card__notice">{item.reason_text}</div>}

      {mode === 'edit' && item.kind === 'transaction' && (
        <ReviewEditForm
          transaction={item.transaction}
          accounts={accounts}
          categories={categories}
          tags={tags}
          onCancel={() => setMode(null)}
          onDirtyChange={onDirtyChange}
          onSaved={(result) => onAct(item, async () => result, {})}
        />
      )}
      {mode === 'create' && (
        <CreateForm
          item={item}
          accounts={accounts}
          onCancel={() => setMode(null)}
          onCreate={(accountId, overrides) => run((api) => api.create(item.task_id, accountId, overrides), {})}
        />
      )}

      {(error || serverError) && (
        <div className="review-card__error" role="alert">
          {error || serverError}
        </div>
      )}

      {mode === null && (
        <div className="review-card__actions">
          {item.kind === 'transaction' && (
            <>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => run((api) => api.approve(item.id), { optimistic: true, haptic: true })}
              >
                Approve
              </button>
              {item.transaction?.type !== 'transfer' && (
                <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => setMode('edit')}>
                  Edit
                </button>
              )}
              <button
                type="button"
                className="btn btn-ghost"
                disabled={busy}
                onClick={() => run((api) => api.discard(item.id), { optimistic: true })}
              >
                Discard
              </button>
            </>
          )}
          {item.kind === 'potential_match' && (
            <>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => run((api) => api.merge(item.task_id), { optimistic: true, haptic: true })}
              >
                Merge
              </button>
              <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => setMode('create')}>
                Create as new
              </button>
            </>
          )}
          {item.kind === 'unlinked' && linksToPortfolio && (
            <Link to="/portfolio" className="btn btn-primary">
              Open Portfolio
            </Link>
          )}
          {item.kind === 'unlinked' && !linksToPortfolio && (
            <button type="button" className="btn btn-primary" disabled={busy} onClick={() => setMode('create')}>
              Create
            </button>
          )}
          {item.kind !== 'transaction' && (
            <button
              type="button"
              className="btn btn-ghost"
              disabled={busy}
              onClick={() => run((api) => api.dismiss(item.task_id), { optimistic: true })}
            >
              Dismiss
            </button>
          )}
          {receiptTaskId && (
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => onViewReceipt(receiptTaskId, item.transaction)}
            >
              View receipt
            </button>
          )}
        </div>
      )}
    </article>
  )
}
