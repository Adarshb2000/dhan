import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useAuth } from '../../context/AuthContext.jsx'
import { dateKey, formatDate, formatTime } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import ReviewEditForm from './ReviewEditForm.jsx'
import DepositReview from './DepositReview.jsx'
import PurchaseGroup from './PurchaseGroup.jsx'
import ReviewSource from './ReviewSource.jsx'

const SOURCE_LABEL = { sms: 'SMS', email: 'Email', receipt: 'Receipt', order_mail: 'Order mail', statement: 'Statement' }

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

// How far a possible match is from the receipt (Phase 22.19): "Receipt Rs 113.57 · paid Rs 114.00 · Rs 0.43 more", and the
// gap in days. Nothing when the amount and the day are the same.
function MatchGap({ item }) {
  const tx = item.transaction
  if (!tx || item.amount == null) return null
  const diff = Number(tx.total_amount) - Number(item.amount)
  const days = Number(item.parsed?.merge?.day_gap || 0)
  const cents = Math.round(Math.abs(diff) * 100)
  if (cents === 0 && days === 0) return null
  const parts = []
  if (cents > 0) {
    parts.push(
      `${item.parsed?.order_mail ? 'Order' : 'Receipt'} ${formatMoney(item.amount, item.currency)} · paid ${formatMoney(tx.total_amount, tx.currency)} · ${formatMoney(
        cents / 100,
        tx.currency,
      )} ${diff > 0 ? 'more' : 'less'}`,
    )
  }
  if (days !== 0) {
    const n = Math.abs(days)
    parts.push(`paid ${n} day${n === 1 ? '' : 's'} ${days > 0 ? 'after' : 'before'} the receipt`)
  }
  return (
    <div className="review-card__notice" data-testid="match-gap">
      {parts.join(' · ')}
    </div>
  )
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

const TIME_SOURCE = {
  sms_body: 'in the text',
  sms_received: 'when the SMS arrived',
  mail_body: 'in the mail',
  mail_date: 'mail date',
  mail_received: 'when the mail arrived',
  receipt_print: 'printed on the receipt',
  statement: 'statement',
  manual: 'typed by you',
}
const KIND_LABEL = { sms: 'SMS', email: 'Email', statement_row: 'Statement', receipt: 'Receipt', statement: 'Statement' }

// One side of a possible duplicate: what the bank said, so the two can be compared by eye.
function DuplicateSide({ title, side, onViewReceipt }) {
  const time = formatTime(side.date, side.time_precision)
  const how = TIME_SOURCE[side.time_source]
  return (
    <div className="review-card__target" aria-label={title}>
      <strong>{title}</strong>
      <span>
        {KIND_LABEL[side.source] || side.source} · {formatMoney(side.amount, side.currency)}
      </span>
      <span>
        {formatDate(side.date)}
        {time ? ` ${time}` : ' (no time)'}
        {time && how ? ` · ${how}` : ''}
        {time ? ` · to the ${side.time_precision}` : ''}
      </span>
      <span>
        {side.account_name || 'No account'}
        {side.last_four ? ` · ending ${side.last_four}` : ''}
      </span>
      {(side.merchant || side.description) && <span>{side.merchant || side.description}</span>}
      <span>{side.reference ? `Ref ${side.reference}` : 'No reference'}</span>
      <ReviewSource origin={side.origin} title={side.merchant || side.description} onViewReceipt={onViewReceipt} />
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
  const [date, setDate] = useState(item.date ? dateKey(item.date) : '')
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
        <button type="button" className="btn btn-secondary" onClick={onCancel}>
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
export default function ReviewCard({ item, accounts, categories, tags, error: serverError, onAct, onRegroup, onViewReceipt, onModeChange, onDirtyChange }) {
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
  const [cardId, setCardId] = useState('') // a card bill payment: which card the user picked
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

  // "One purchase" or "Separate": the server groups again, so the whole list is loaded again.
  async function regroup(fn, message) {
    setError('')
    setBusy(true)
    try {
      await onRegroup(fn, message)
    } catch (err) {
      setError(err.response?.data?.detail || 'Action failed.')
    } finally {
      setBusy(false)
    }
  }

  const asking = Boolean(item.group && !item.group.sure) // say first whether these are one purchase
  const samePurchase = item.parsed?.merge?.why_code === 'same_purchase'
  const receiptTaskId = item.receipt_task_id
  const isReceiptCopy = item.kind === 'possible_duplicate' && item.source === 'receipt' && item.duplicate?.this?.source === 'receipt' && item.duplicate?.other?.source === 'receipt'
  // A locked investment PDF links to Portfolio; a locked receipt stays an ordinary unlinked item.
  const linksToPortfolio =
    item.reason === 'holdings_statement' ||
    item.reason === 'investment_document' ||
    (item.reason === 'pdf_locked' && Boolean(item.parsed?.investment_document))

  return (
    <article className="review-card glass animate-fade-in">
      <div className="review-card__head">
        <SourceBadge source={item.parsed?.order_mail ? 'order_mail' : item.source} />
        <Confidence confidence={item.confidence} />
        {item.kind === 'unlinked' && item.reason && (
          <span className="review-card__notice">
            {item.reason === 'no_income_category'
              ? 'Needs an income category'
              : linksToPortfolio
                ? 'Investment document'
                : item.reason === 'possible_duplicate'
                  ? 'Possible duplicate'
                  : item.reason === 'awaiting_payment'
                    ? 'Waiting for its payment'
                    : 'Needs an account'}
          </span>
        )}
      </div>

      <div className="review-card__main">
        <span className="review-card__title" title={item.description || undefined}>{item.description || 'No description'}</span>
        <span className="amount review-card__amount">{item.amount != null ? formatMoney(item.amount, currency) : '—'}</span>
      </div>
      <div className="review-card__meta">
        <span>
          {item.date ? formatDate(item.date) : 'No date'}
          {item.kind === 'possible_duplicate' && item.duplicate?.this.time_precision !== 'day'
            ? ` ${formatTime(item.date, item.duplicate?.this.time_precision)}`
            : ''}
        </span>
        <span>{item.account_name || 'No account'}</span>
        {item.categories.length > 0 && <span>{item.categories.join(', ')}</span>}
      </div>
      {item.date_note && (
        <div className="review-card__notice" data-testid="date-note">
          {item.date_note}
        </div>
      )}

      {item.kind !== 'possible_duplicate' && item.kind !== 'possible_transfer' && (
        <ReviewSource origin={item.origin} title={item.description} />
      )}

      {item.kind === 'potential_match' && (
        <>
          <div className="review-card__notice">
            {samePurchase
              ? 'This may be the same purchase as one already in your records: a mail or receipt like it is on that payment. If it is another purchase, leave it: its own payment will pick it up.'
              : 'This may match an existing transaction'}
          </div>
          <MatchGap item={item} />
          <TargetSummary tx={item.transaction} />
        </>
      )}
      {item.kind === 'unlinked' && <div className="review-card__notice">{item.reason_text}</div>}
      {item.kind === 'possible_duplicate' && item.duplicate && (
        <>
          <div className="review-card__notice">Possible duplicate: {item.duplicate.reason}</div>
          {isReceiptCopy && (
            <div className="review-card__notice">
              If these are the same receipt, the copy with more items is kept and the other becomes a source you can undo.
            </div>
          )}
          <DuplicateSide title="This one" side={item.duplicate.this} onViewReceipt={onViewReceipt} />
          <DuplicateSide title="Already in your records" side={item.duplicate.other} onViewReceipt={onViewReceipt} />
        </>
      )}

      {item.kind === 'possible_transfer' && item.transfer && (
        <>
          <div className="review-card__notice">{item.transfer.reason}</div>
          <DuplicateSide title="This one" side={item.transfer.this} onViewReceipt={onViewReceipt} />
          {item.transfer.other && (
            <DuplicateSide title="Possibly the other side" side={item.transfer.other} onViewReceipt={onViewReceipt} />
          )}
          {item.transfer.other && item.transfer.reward_amount && (
            <div className="review-card__notice">
              If this is one card payment, the extra {formatMoney(item.transfer.reward_amount, currency)} the card received is
              added as a small reward income.
            </div>
          )}
          {!item.transfer.other && (item.transfer.rule !== 'atm_cash' || item.transfer.cards.length > 1) && (
            <div className="form-field">
              <label htmlFor={`rc-card-${item.id}`}>{item.transfer.rule === 'atm_cash' ? 'Which Cash account?' : 'Which card?'}</label>
              <select id={`rc-card-${item.id}`} value={cardId} onChange={(e) => setCardId(e.target.value)}>
                <option value="">{item.transfer.rule === 'atm_cash' ? 'Choose a Cash account' : 'Choose a card'}</option>
                {item.transfer.cards.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                    {c.last_four ? ` ending ${c.last_four}` : ''}
                  </option>
                ))}
              </select>
            </div>
          )}
        </>
      )}

      {item.kind === 'fixed_deposit' && item.deposit && <DepositReview item={item} run={run} busy={busy} />}

      <PurchaseGroup
        group={item.group}
        currency={currency}
        busy={busy}
        onViewReceipt={onViewReceipt}
        onSeparate={(m) => regroup((api) => api.separate(m.task_id), 'Separated. It has its own card now.')}
      />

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
          onCreate={(accountId, overrides) =>
            run((api) => api.create(item.task_id, accountId, overrides), {
              offerLink: item.parsed?.verified_sender
                ? {
                    taskId: item.task_id,
                    accountId,
                    accountName: accounts.find((a) => a.id === accountId)?.name,
                    kind: item.parsed.verified_sender.kind,
                    label: item.parsed.verified_sender.label,
                  }
                : null,
            })
          }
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
                <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setMode('edit')}>
                  Edit
                </button>
              )}
              <button
                type="button"
                className="btn btn-danger"
                disabled={busy}
                onClick={() => run((api) => api.discard(item.id), { optimistic: true })}
              >
                Discard
              </button>
            </>
          )}
          {item.kind === 'possible_duplicate' && (
            <>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => run((api) => api.duplicateSame(item.id), {
                    optimistic: true,
                    haptic: true,
                    message: isReceiptCopy
                      ? "Marked as the same. The receipt with more items was kept. Undo it from Sources."
                      : "Marked as the same. Undo it from the other transaction's Sources.",
                  })}
              >
                {isReceiptCopy ? 'Same (keep the one with more items)' : 'Same'}
              </button>
              <button
                type="button"
                className="btn btn-secondary"
                disabled={busy}
                onClick={() => run((api) => api.duplicateDifferent(item.id), { optimistic: true, haptic: true })}
              >
                Different
              </button>
              <button
                type="button"
                className="btn btn-secondary"
                disabled={busy}
                onClick={() => run((api) => api.duplicateNotAPurchase(item.id), { optimistic: true })}
              >
                Not a purchase
              </button>
            </>
          )}
          {item.kind === 'possible_transfer' && (
            <>
              {item.transfer?.rule === 'atm_cash' && item.transfer.cards.length <= 1 ? (
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={busy}
                  onClick={() => run((api) => api.transferPair(item.id), {
                    optimistic: true,
                    haptic: true,
                    message: 'Moved to Cash. Undo it from the transaction.',
                  })}
                >
                  Moved to Cash
                </button>
              ) : item.transfer?.other ? (
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={busy}
                  onClick={() => run((api) => api.transferPair(item.id), {
                    optimistic: true,
                    haptic: true,
                    message: 'Paired as a transfer. Undo it from the transaction.',
                  })}
                >
                  Transfer between my accounts
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={busy || !cardId}
                  onClick={() => run((api) => api.transferToCard(item.id, cardId), {
                    optimistic: true,
                    haptic: true,
                    message: item.transfer?.rule === 'atm_cash'
                      ? 'Moved to Cash. Undo it from the transaction.'
                      : 'Booked as a payment to your card. Undo it from the transaction.',
                  })}
                >
                  {item.transfer?.rule === 'atm_cash' ? 'Moved to this Cash account' : 'Paid to this card'}
                </button>
              )}
              <button
                type="button"
                className="btn btn-secondary"
                disabled={busy}
                onClick={() => run((api) => api.transferNotATransfer(item.id), { optimistic: true })}
              >
                {item.transfer?.other ? 'Not a transfer' : item.transfer?.rule === 'atm_cash' ? 'Not a cash withdrawal' : 'Not a card bill'}
              </button>
            </>
          )}
          {asking && (
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy}
              onClick={() =>
                regroup(
                  (api) => api.samePurchase(item.task_id, [item.task_id, ...item.group.members.map((m) => m.task_id)]),
                  'Kept as one purchase.',
                )
              }
            >
              One purchase
            </button>
          )}
          {item.kind === 'potential_match' && !asking && (
            <>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => run((api) => api.merge(item.task_id), { optimistic: true, haptic: true })}
              >
                {samePurchase ? 'Same purchase' : 'Merge'}
              </button>
              <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setMode('create')}>
                Create as new
              </button>
            </>
          )}
          {item.kind === 'unlinked' && linksToPortfolio && (
            <Link to="/portfolio" className="btn btn-primary">
              Open Portfolio
            </Link>
          )}
          {item.kind === 'unlinked' && !linksToPortfolio && !asking && (
            <button type="button" className="btn btn-primary" disabled={busy} onClick={() => setMode('create')}>
              {item.reason === 'possible_duplicate' ? 'Different, add it' : item.reason === 'awaiting_payment' ? 'Book it on an account…' : 'Create'}
            </button>
          )}
          {item.kind !== 'transaction' && item.kind !== 'possible_duplicate' && item.kind !== 'possible_transfer' && item.kind !== 'fixed_deposit' && !asking && (
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy}
              onClick={() => run((api) => api.dismiss(item.task_id), { optimistic: true })}
            >
              {item.reason === 'possible_duplicate' ? 'Same, drop this' : 'Dismiss'}
            </button>
          )}
          {receiptTaskId && (
            <button
              type="button"
              className="btn btn-secondary"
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
