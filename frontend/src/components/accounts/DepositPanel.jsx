import { useState } from 'react'
import { Link } from 'react-router-dom'
import { closeDeposit, findDebit, renewDeposit, reopenDeposit, undoRenewal } from '../../api/deposits.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import { maturesText } from './accountTypes.js'

// "Go to it in Review": opens Review at that very item (the server gives the key, "<kind>:<id>").
function ReviewLink({ reviewKey }) {
  if (!reviewKey) return null
  return (
    <>
      {' '}
      <Link to={`/review?focus=${encodeURIComponent(reviewKey)}`} className="link-btn">
        Go to it in Review
      </Link>
    </>
  )
}

const STATUS = {
  review: 'Waiting for you in Review',
  awaiting_source: 'Waiting for the bank debit',
  open: 'Open',
  matured: 'Paid out',
  closed: 'Closed',
}

// The terms of a fixed deposit made from an FD advice, with "Matures in N days" and the two things the user does by
// hand: renew it (the interest is booked into the deposit and the new terms replace the old) or mark it closed.
export default function DepositPanel({ account, onChanged }) {
  const deposit = account.deposit
  const toast = useToast()
  const [renewing, setRenewing] = useState(false)
  const [form, setForm] = useState({ maturity_date: '', maturity_amount: '', rate: '' })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  if (!deposit) return null
  const currency = account.currency
  const matures = maturesText(deposit)

  async function run(fn, done) {
    setBusy(true)
    setError('')
    try {
      await fn()
      toast.success(done)
      setRenewing(false)
      onChanged()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not do that.')
    } finally {
      setBusy(false)
    }
  }

  // The same single-candidate rule as the automatic link: funded, or the reason no debit was taken.
  async function lookAgain() {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const found = await findDebit(deposit.id)
      if (found.funded) {
        toast.success('Found the debit that paid for this deposit')
        onChanged()
      } else {
        setNotice(found.reason || 'No single debit fits yet.')
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not look for the debit.')
    } finally {
      setBusy(false)
    }
  }

  function renew(e) {
    e.preventDefault()
    const payload = { maturity_date: form.maturity_date, maturity_amount: form.maturity_amount }
    if (form.rate) payload.rate = form.rate
    const ok = window.confirm(
      `Renew this deposit until ${form.maturity_date} for ${formatMoney(form.maturity_amount, currency)}? The interest earned so far is added to the deposit as income. You can undo it from this page.`,
    )
    if (!ok) return undefined
    return run(() => renewDeposit(deposit.id, payload), 'Deposit renewed')
  }

  return (
    <section className="deposit-panel glass" aria-label="Fixed deposit details">
      {matures && <div className="deposit-panel__matures">{matures}</div>}
      <div className="deposit-panel__row">
        <span>Status</span>
        <span>{STATUS[deposit.status] || deposit.status}</span>
      </div>
      {deposit.principal && (
        <div className="deposit-panel__row">
          <span>Deposited</span>
          <span>{formatMoney(deposit.principal, currency)}</span>
        </div>
      )}
      {deposit.rate && (
        <div className="deposit-panel__row">
          <span>Interest rate</span>
          <span>{Number(deposit.rate)}% a year</span>
        </div>
      )}
      {deposit.period_text && (
        <div className="deposit-panel__row">
          <span>Period</span>
          <span>{deposit.period_text}</span>
        </div>
      )}
      {deposit.maturity_date && (
        <div className="deposit-panel__row">
          <span>Matures on</span>
          <span>{formatDate(deposit.maturity_date)}</span>
        </div>
      )}
      {deposit.maturity_amount && (
        <div className="deposit-panel__row">
          <span>Maturity amount</span>
          <span>{formatMoney(deposit.maturity_amount, currency)}</span>
        </div>
      )}
      {deposit.source_account_name && deposit.status !== 'awaiting_source' && (
        <div className="deposit-panel__row">
          <span>Paid from</span>
          <span>{deposit.source_account_name}</span>
        </div>
      )}
      {deposit.maturity_instruction && (
        <div className="deposit-panel__row">
          <span>At maturity</span>
          <span>{deposit.maturity_instruction}</span>
        </div>
      )}
      {deposit.funding_pending && (
        <div className="review-card__notice">
          The bank debit that paid for this deposit waits for approval in Review. The balance counts it once approved.
          <ReviewLink reviewKey={deposit.funding_review_key} />
        </div>
      )}
      {deposit.closure_pending && (
        <div className="review-card__notice">
          A credit that may be this deposit paying out waits in Review.
          <ReviewLink reviewKey={deposit.closure_review_key} />
        </div>
      )}
      {error && <div className="form-error" role="alert">{error}</div>}
      {notice && <div className="review-card__notice" role="status">{notice}</div>}

      {(deposit.status === 'open' || deposit.status === 'awaiting_source') && !renewing && (
        <div className="account-actions">
          {deposit.status === 'open' && (
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setRenewing(true)}>
              Renew
            </button>
          )}
          {deposit.status === 'awaiting_source' && (
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={lookAgain}>
              Look for the debit again
            </button>
          )}
          <button
            type="button"
            className="btn btn-secondary"
            disabled={busy}
            onClick={() => {
              if (window.confirm('Mark this deposit as closed? No money moves: when the payout reaches your bank it is still booked as the deposit paying out, once. You can reopen it.')) {
                run(() => closeDeposit(deposit.id), 'Marked as closed')
              }
            }}
          >
            Mark closed
          </button>
          {deposit.can_undo_renew && (
            <button
              type="button"
              className="btn btn-secondary"
              disabled={busy}
              onClick={() => {
                if (window.confirm('Undo the last renewal? The old terms come back and the interest it booked is removed.')) {
                  run(() => undoRenewal(deposit.id), 'Renewal undone')
                }
              }}
            >
              Undo renewal
            </button>
          )}
        </div>
      )}
      {deposit.can_reopen && (
        <div className="account-actions">
          <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => run(() => reopenDeposit(deposit.id), 'Deposit reopened')}>
            Reopen
          </button>
        </div>
      )}
      {renewing && (
        <form className="deposit-panel__form" onSubmit={renew}>
          <p className="muted">
            The interest earned so far is added to the deposit as income. Enter the terms of the renewed deposit.
          </p>
          <label htmlFor="renew-date">New maturity date</label>
          <input id="renew-date" type="date" required value={form.maturity_date} onChange={(e) => setForm({ ...form, maturity_date: e.target.value })} />
          <label htmlFor="renew-amount">New maturity amount</label>
          <input id="renew-amount" type="number" step="0.01" min="0" required value={form.maturity_amount} onChange={(e) => setForm({ ...form, maturity_amount: e.target.value })} />
          <label htmlFor="renew-rate">New rate (optional)</label>
          <input id="renew-rate" type="number" step="0.001" min="0" value={form.rate} onChange={(e) => setForm({ ...form, rate: e.target.value })} />
          <div className="account-actions">
            <button type="button" className="btn btn-secondary" onClick={() => setRenewing(false)}>
              Cancel
            </button>
            <button type="submit" className="btn btn-primary" disabled={busy}>
              Renew
            </button>
          </div>
        </form>
      )}
    </section>
  )
}
