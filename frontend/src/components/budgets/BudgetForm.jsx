import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import CategoryMultiSelect from './CategoryMultiSelect.jsx'

const PERIOD_TYPES = [
  { value: 'daily', label: 'Daily' },
  { value: 'weekly', label: 'Weekly' },
  { value: 'biweekly', label: 'Every 2 weeks' },
  { value: 'monthly', label: 'Monthly' },
  { value: 'quarterly', label: 'Quarterly' },
  { value: 'half_yearly', label: 'Half-yearly' },
  { value: 'yearly', label: 'Yearly' },
]

export default function BudgetForm({ categories, budget, onClose, onSaved }) {
  const isEdit = Boolean(budget)
  const [name, setName] = useState(budget?.name || '')
  const [amount, setAmount] = useState(budget ? String(budget.amount) : '')
  const [periodType, setPeriodType] = useState(budget?.period_type || 'monthly')
  const [startDate, setStartDate] = useState(budget?.start_date ? String(budget.start_date).slice(0, 10) : '')
  const [categoryIds, setCategoryIds] = useState(budget?.category_ids || [])
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const canSubmit =
    name.trim() !== '' && Number(amount) > 0 && categoryIds.length > 0

  async function handleSubmit() {
    setError('')
    setSubmitting(true)
    try {
      await onSaved({
        name: name.trim(),
        amount,
        period_type: periodType,
        start_date: startDate || null,
        category_ids: categoryIds,
      })
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not save budget.')
      setSubmitting(false)
    }
  }

  return (
    <Modal title={isEdit ? 'Edit budget' : 'New budget'} onClose={onClose}>
      <div className="budget-form">
        <div className="form-field">
          <label htmlFor="budget-name">Name</label>
          <input
            id="budget-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Monthly groceries"
            autoFocus
          />
        </div>

        <div className="form-row">
          <div className="form-field">
            <label htmlFor="budget-amount">Amount (₹)</label>
            <input
              id="budget-amount"
              type="number"
              step="0.01"
              min="0"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
              placeholder="5000"
            />
          </div>
          <div className="form-field">
            <label htmlFor="budget-period">Period</label>
            <select id="budget-period" value={periodType} onChange={(e) => setPeriodType(e.target.value)}>
              {PERIOD_TYPES.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="form-field">
          <label htmlFor="budget-start">Start date (optional)</label>
          <input
            id="budget-start"
            type="date"
            value={startDate}
            onChange={(e) => setStartDate(e.target.value)}
          />
          <p className="budget-form__hint">Defaults to the creation date. Anchors the period counting.</p>
        </div>

        <div className="form-field">
          <span className="component-editor__label">Categories (leaves only)</span>
          <CategoryMultiSelect categories={categories} value={categoryIds} onChange={setCategoryIds} />
        </div>

        {categoryIds.length === 0 && <p className="budget-form__hint">Pick at least one category.</p>}

        {error && <div className="form-error">{error}</div>}

        <div className="modal__actions">
          <button type="button" className="btn btn-secondary" onClick={onClose}>
            Cancel
          </button>
          <button type="button" className="btn btn-primary" onClick={handleSubmit} disabled={submitting || !canSubmit}>
            {submitting ? 'Saving…' : isEdit ? 'Save' : 'Create'}
          </button>
        </div>
      </div>
    </Modal>
  )
}
