import { useState } from 'react'
import { createSplit, deleteSplit } from '../../api/splits.js'
import { formatMoney } from '../../utils/money.js'
import './Splits.css'

const TYPE_LABELS = { owed_to_me: 'Owes me', i_owe: 'I owe' }

function toCents(value) {
  return Math.round((Number(value) || 0) * 100)
}

function emptyRow(components) {
  return {
    key: Math.random().toString(36).slice(2),
    person_name: '',
    amount: '',
    type: 'owed_to_me',
    component_id: components.length === 1 ? components[0].id : '',
  }
}

// Mirrors the backend §7 rules so the user gets field-level errors, not a 422:
// component required when the transaction has >1 components, and the sum of
// owed_to_me on a component (existing + drafts) may not exceed its amount.
function validate(rows, tx) {
  const comps = tx.components
  const errors = rows.map(() => ({}))
  const owedByTarget = new Map()
  for (const split of tx.splits) {
    if (split.type !== 'owed_to_me') continue
    const key = split.component_id || 'total'
    owedByTarget.set(key, (owedByTarget.get(key) || 0) + toCents(split.amount))
  }
  rows.forEach((row, i) => {
    const e = errors[i]
    if (!row.person_name.trim()) e.person_name = 'Enter a name'
    if (toCents(row.amount) <= 0) e.amount = 'Enter an amount above 0'
    if (comps.length > 1 && !row.component_id) e.component_id = 'Choose which component'
    if (row.type === 'owed_to_me' && toCents(row.amount) > 0) {
      const key = row.component_id || (comps.length === 1 ? comps[0].id : 'total')
      owedByTarget.set(key, (owedByTarget.get(key) || 0) + toCents(row.amount))
    }
  })
  rows.forEach((row, i) => {
    if (row.type !== 'owed_to_me' || errors[i].amount) return
    const key = row.component_id || (comps.length === 1 ? comps[0].id : 'total')
    const target = key === 'total' ? tx.total_amount : comps.find((c) => c.id === key)?.amount
    if (target != null && owedByTarget.get(key) > toCents(target)) {
      errors[i].amount = `Owed amounts exceed ${formatMoney(target, tx.currency)}`
    }
  })
  return errors
}

export default function SplitEditor({ transaction: tx, onChanged, startOpen = false }) {
  const [rows, setRows] = useState(() => (startOpen ? [emptyRow(tx.components)] : []))
  const [submitted, setSubmitted] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const errors = validate(rows, tx)
  const hasErrors = errors.some((e) => Object.keys(e).length > 0)
  const draftOwed = rows
    .filter((r) => r.type === 'owed_to_me')
    .reduce((sum, r) => sum + toCents(r.amount), 0)
  const projectedNet = (toCents(tx.net_amount) - draftOwed) / 100

  function updateRow(key, patch) {
    setRows((prev) => prev.map((r) => (r.key === key ? { ...r, ...patch } : r)))
  }

  async function handleSave() {
    setSubmitted(true)
    if (hasErrors) return
    setBusy(true)
    setError('')
    const remaining = []
    let failure = ''
    for (const row of rows) {
      if (failure) {
        remaining.push(row)
        continue
      }
      try {
        await createSplit(tx.id, {
          person_name: row.person_name.trim(),
          amount: row.amount,
          type: row.type,
          component_id: row.component_id || null,
        })
      } catch (err) {
        failure = err.response?.data?.detail || 'Could not save split.'
        remaining.push(row)
      }
    }
    setBusy(false)
    setRows(remaining)
    if (failure) setError(typeof failure === 'string' ? failure : 'Could not save split.')
    else setSubmitted(false)
    await onChanged?.()
  }

  async function handleDelete(split) {
    setError('')
    try {
      await deleteSplit(split.id)
      await onChanged?.()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not delete split.')
    }
  }

  const compLabel = (id) => tx.components.find((c) => c.id === id)?.category_name || 'Uncategorised'

  return (
    <section className="split-editor">
      <h2 className="section-title">Splits</h2>

      <div className="split-compare glass">
        <div className="split-compare__col">
          <span className="split-compare__label">Gross paid</span>
          <span className="amount split-compare__value">{formatMoney(tx.gross_amount, tx.currency)}</span>
        </div>
        <div className="split-compare__col split-compare__col--net">
          <span className="split-compare__label">Net counted toward budget</span>
          <span className="amount split-compare__value accent-text">{formatMoney(tx.net_amount, tx.currency)}</span>
          {draftOwed > 0 && (
            <span className="split-compare__projected">
              after these splits: {formatMoney(projectedNet, tx.currency)}
            </span>
          )}
        </div>
        <p className="split-compare__explain">
          You paid the gross amount, but money others owe you is not your spending: only the net share counts
          toward budgets and category totals.
        </p>
      </div>

      {tx.splits.length > 0 && (
        <div className="split-list glass">
          {tx.splits.map((split) => (
            <div key={split.id} className={`split-item${split.is_settled ? ' split-item--settled' : ''}`}>
              <div className="split-item__body">
                <div className="split-item__name">{split.person_name}</div>
                <div className="split-item__meta">
                  {TYPE_LABELS[split.type]}
                  {split.component_id && tx.components.length > 1 ? ` · ${compLabel(split.component_id)}` : ''}
                  {split.is_settled ? ` · settled ${split.settled_date || ''}` : ''}
                </div>
              </div>
              <div className={`amount split-item__amount split-item__amount--${split.type}`}>
                {formatMoney(split.amount, tx.currency)}
              </div>
              {!split.is_settled && (
                <button
                  type="button"
                  className="split-item__remove"
                  onClick={() => handleDelete(split)}
                  aria-label={`Remove split with ${split.person_name}`}
                >
                  ×
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {rows.map((row, i) => {
        const e = submitted ? errors[i] : {}
        return (
          <div key={row.key} className="split-row glass">
            <div className="split-row__grid">
              <div className="form-field">
                <label htmlFor={`sp-person-${row.key}`}>Person</label>
                <input
                  id={`sp-person-${row.key}`}
                  value={row.person_name}
                  maxLength={100}
                  onChange={(ev) => updateRow(row.key, { person_name: ev.target.value })}
                  placeholder="Name"
                />
                {e.person_name && <p className="split-row__error">{e.person_name}</p>}
              </div>
              <div className="form-field">
                <label htmlFor={`sp-amount-${row.key}`}>Amount</label>
                <input
                  id={`sp-amount-${row.key}`}
                  type="number"
                  step="0.01"
                  min="0"
                  value={row.amount}
                  onChange={(ev) => updateRow(row.key, { amount: ev.target.value })}
                  placeholder="0.00"
                />
                {e.amount && <p className="split-row__error">{e.amount}</p>}
              </div>
              <div className="form-field">
                <label htmlFor={`sp-type-${row.key}`}>Type</label>
                <select
                  id={`sp-type-${row.key}`}
                  value={row.type}
                  onChange={(ev) => updateRow(row.key, { type: ev.target.value })}
                >
                  <option value="owed_to_me">They owe me</option>
                  <option value="i_owe">I owe them</option>
                </select>
              </div>
              {tx.components.length > 1 && (
                <div className="form-field">
                  <label htmlFor={`sp-comp-${row.key}`}>Component</label>
                  <select
                    id={`sp-comp-${row.key}`}
                    value={row.component_id}
                    onChange={(ev) => updateRow(row.key, { component_id: ev.target.value })}
                  >
                    <option value="">Select component</option>
                    {tx.components.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.category_name || 'Uncategorised'} · {formatMoney(c.amount, tx.currency)}
                      </option>
                    ))}
                  </select>
                  {e.component_id && <p className="split-row__error">{e.component_id}</p>}
                </div>
              )}
            </div>
            <button
              type="button"
              className="btn btn-secondary split-row__remove"
              onClick={() => setRows((prev) => prev.filter((r) => r.key !== row.key))}
            >
              Remove row
            </button>
          </div>
        )
      })}

      {error && <div className="form-error">{error}</div>}

      <div className="split-actions">
        <button
          type="button"
          className="btn btn-secondary"
          onClick={() => setRows((prev) => [...prev, emptyRow(tx.components)])}
        >
          {rows.length === 0 ? 'Split this' : '+ Add person'}
        </button>
        {rows.length > 0 && (
          <button type="button" className="btn btn-primary" onClick={handleSave} disabled={busy}>
            {busy ? 'Saving…' : 'Save splits'}
          </button>
        )}
      </div>
    </section>
  )
}
