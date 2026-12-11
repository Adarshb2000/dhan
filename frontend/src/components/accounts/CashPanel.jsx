import { useEffect, useState } from 'react'
import { atmHistory, moveAtmHistory } from '../../api/accounts.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatMoney } from '../../utils/money.js'

// The Cash account (Phase 22.9): what is kept on hand, and a way to move past ATM withdrawals into it.
export default function CashPanel({ account, onChanged }) {
  const toast = useToast()
  const [count, setCount] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const isCash = account.type === 'cash'

  useEffect(() => {
    if (!isCash) return undefined
    let live = true
    atmHistory(account.id)
      .then((r) => live && setCount(r.count))
      .catch(() => live && setCount(null))
    return () => {
      live = false
    }
  }, [account.id, isCash])

  if (!isCash) return null

  async function move() {
    setBusy(true)
    setError('')
    try {
      const { moved, left } = await moveAtmHistory(account.id)
      toast.success(moved === 1 ? '1 withdrawal moved into Cash' : `${moved} withdrawals moved into Cash`)
      setCount(left)
      onChanged()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not move the withdrawals.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="cash-panel glass" aria-label="Cash details">
      <div className="deposit-panel__row">
        <span>Kept on hand</span>
        <span>{formatMoney(account.cash_kept || '0', account.currency)}</span>
      </div>
      <p className="cash-panel__hint">
        Each month paisa books what is left of the cash you withdrew, above this amount, as &quot;Cash spent, not
        itemised&quot;. Change it from Edit.
      </p>
      {error && <div className="form-error" role="alert">{error}</div>}
      {count > 0 && (
        <div className="cash-panel__move">
          <span>
            {count === 1 ? '1 past ATM withdrawal is still an expense.' : `${count} past ATM withdrawals are still expenses.`}
          </span>
          <button type="button" className="btn btn-secondary" disabled={busy} onClick={move}>
            {busy ? 'Moving…' : 'Move past ATM withdrawals into Cash'}
          </button>
        </div>
      )}
      {count === 0 && <p className="cash-panel__hint">Every past ATM withdrawal is already in Cash.</p>}
    </section>
  )
}
