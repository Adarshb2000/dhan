import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { formatMoney } from '../../utils/money.js'

// "Set budgets from my spending": one row per main group with spend, ticked unless the group already has a budget.
// The amount is the monthly average of the last 3 full months, rounded up to 500, and can be edited before creating.
export default function SuggestionsSheet({ data, currency, onClose, onCreate }) {
  const [picked, setPicked] = useState(() => new Set(data.suggestions.filter((s) => !s.has_budget).map((s) => s.group_path)))
  const [amounts, setAmounts] = useState(() => Object.fromEntries(data.suggestions.map((s) => [s.group_path, String(Number(s.suggested))])))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const chosen = data.suggestions.filter((s) => picked.has(s.group_path) && Number(amounts[s.group_path]) > 0)

  function toggle(path) {
    setPicked((current) => {
      const next = new Set(current)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  }

  async function submit() {
    setBusy(true)
    setError('')
    try {
      await onCreate(chosen.map((s) => ({ group_path: s.group_path, amount: String(Number(amounts[s.group_path])) })))
    } catch (err) {
      const detail = err.response?.data?.detail
      setError(typeof detail === 'string' ? detail : 'Could not create the budgets.')
      setBusy(false)
    }
  }

  return (
    <Modal title="Set budgets from my spending" onClose={busy ? () => {} : onClose}>
      <p className="budgets-hint">
        Monthly average of {data.months.join(', ')}, rounded up to the nearest 500. What others owe you in splits is not counted.
      </p>
      {data.suggestions.length === 0 ? (
        <p className="muted">There is no spending in those months yet.</p>
      ) : (
        <ul className="suggest-list">
          {data.suggestions.map((s) => (
            <li key={s.group_path} className="suggest-row">
              <label className="suggest-row__pick">
                <input
                  type="checkbox"
                  checked={picked.has(s.group_path)}
                  disabled={s.has_budget || busy}
                  onChange={() => toggle(s.group_path)}
                />
                <span className="suggest-row__text">
                  <span className="suggest-row__name">{s.group_name}</span>
                  <span className="suggest-row__meta">
                    {s.has_budget
                      ? 'Already has a budget'
                      : `Average ${formatMoney(s.monthly_average, currency)} a month`}
                  </span>
                </span>
              </label>
              <input
                className="amount suggest-row__amount"
                type="number"
                inputMode="decimal"
                min="1"
                step="500"
                aria-label={`${s.group_name} monthly amount`}
                value={amounts[s.group_path]}
                disabled={s.has_budget || busy || !picked.has(s.group_path)}
                onChange={(e) => setAmounts((a) => ({ ...a, [s.group_path]: e.target.value }))}
              />
            </li>
          ))}
        </ul>
      )}
      {error && <div className="form-error">{error}</div>}
      <div className="modal__actions">
        <button type="button" className="btn btn-secondary" onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn btn-primary" onClick={submit} disabled={busy || chosen.length === 0}>
          {busy ? 'Creating…' : `Create ${chosen.length} budget${chosen.length === 1 ? '' : 's'}`}
        </button>
      </div>
    </Modal>
  )
}
