import { useState } from 'react'
import { setBalance, setBalancePreview } from '../../api/accounts.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatMoney } from '../../utils/money.js'

// "Set balance" (Phase 22.17): say what the balance is today; paisa moves the opening balance to match. No transaction
// is made, so budgets and reports do not change. A credit card is entered as an amount owed (the account page shows
// it with a minus sign) or, after an overpayment, an amount in credit (shown plus). A brokerage account sets its cash only; holdings are valued from snapshots, apart from it.
const DERIVED = ['splits', 'deposit', 'cash']

function cents(value) {
  const n = Number(value)
  return Number.isFinite(n) ? Math.round(n * 100) : null
}

export default function SetBalance({ account, onChanged }) {
  const toast = useToast()
  const [open, setOpen] = useState(false)
  const [info, setInfo] = useState(null)
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [inCredit, setInCredit] = useState(false) // a card paid beyond its bill holds money: a plus balance
  const isCard = account.type === 'credit_card'

  if (DERIVED.includes(account.type)) return null

  async function start() {
    setOpen(true)
    setError('')
    setValue('')
    setInCredit(false)
    try {
      setInfo(await setBalancePreview(account.id))
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not read the balance.')
    }
  }

  const typed = value === '' ? null : cents(value)
  const target = typed == null ? null : isCard ? (inCredit ? Math.abs(typed) : -Math.abs(typed)) : typed
  const current = info ? cents(info.balance) : null
  const diff = target != null && current != null ? target - current : null
  const money = (c) => formatMoney((c / 100).toFixed(2), account.currency)

  async function save() {
    setBusy(true)
    setError('')
    try {
      await setBalance(account.id, (target / 100).toFixed(2))
      toast.success('Balance set')
      setOpen(false)
      onChanged()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not set the balance.')
    } finally {
      setBusy(false)
    }
  }

  if (!open) {
    return (
      <button type="button" className="btn btn-secondary" onClick={start}>
        Set balance
      </button>
    )
  }

  const pending = info?.pending_count || 0
  return (
    <section className="set-balance glass" aria-label="Set balance">
      {isCard && (
        <fieldset className="set-balance__side">
          <legend>Today the card is</legend>
          <label>
            <input type="radio" name="set-balance-side" checked={!inCredit} onChange={() => setInCredit(false)} /> Owed
          </label>
          <label>
            <input type="radio" name="set-balance-side" checked={inCredit} onChange={() => setInCredit(true)} /> In credit (overpaid)
          </label>
        </fieldset>
      )}
      <label htmlFor="set-balance-value">
        {isCard ? (inCredit ? 'Amount in credit today' : 'Amount owed today') : account.type === 'brokerage' ? 'Cash balance today' : 'Balance today'}
      </label>
      <input
        id="set-balance-value"
        type="number"
        step="0.01"
        inputMode="decimal"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder="0.00"
      />
      {info && (
        <div className="set-balance__rows">
          <div className="deposit-panel__row">
            <span>Balance now</span>
            <span>{money(current)}</span>
          </div>
          {target != null && (
            <>
              <div className="deposit-panel__row">
                <span>New balance</span>
                <span>{money(target)}</span>
              </div>
              <div className="deposit-panel__row">
                <span>Difference</span>
                <span>
                  {diff > 0 ? '+' : diff < 0 ? '−' : ''}
                  {money(Math.abs(diff))}
                </span>
              </div>
            </>
          )}
        </div>
      )}
      {pending > 0 && (
        <p className="set-balance__warn" role="status">
          {pending === 1 ? '1 item still waits' : `${pending} items still wait`} in Review; approving{' '}
          {pending === 1 ? 'it' : 'them'} will move the balance again. Clear Review first for an exact figure.
        </p>
      )}
      <p className="cash-panel__hint">
        This changes the opening balance only. No transaction is made, so budgets and reports stay as they are.
      </p>
      {error && <div className="form-error" role="alert">{error}</div>}
      <div className="set-balance__actions">
        <button type="button" className="btn btn-primary" disabled={busy || target == null || !info} onClick={save}>
          {busy ? 'Saving…' : 'Save balance'}
        </button>
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setOpen(false)}>
          Cancel
        </button>
      </div>
    </section>
  )
}
