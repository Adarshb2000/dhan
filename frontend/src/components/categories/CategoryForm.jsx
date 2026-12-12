import { useEffect, useState } from 'react'
import Modal from '../ui/Modal.jsx'
import EmojiPicker from '../ui/EmojiPicker.jsx'
import { listCategories } from '../../api/categories.js'

const LIMIT_PERIODS = [
  { value: 'monthly', label: 'Monthly' },
  { value: 'weekly', label: 'Weekly' },
  { value: 'yearly', label: 'Yearly' },
]

// Edit / create-child form for a category. Parent is a plain flat <select>
// (indented by path) — the tree picker used elsewhere is single-select
// leaves-only and cannot represent "any node" without forking it.
export default function CategoryForm({ category, presetParentId, onClose, onSaved }) {
  const isEdit = Boolean(category)
  const [name, setName] = useState(category?.name || '')
  const [parentId, setParentId] = useState(
    category ? category.parent_id || '' : presetParentId || ''
  )
  const [limit, setLimit] = useState(
    category?.spending_limit != null ? String(category.spending_limit) : ''
  )
  const [period, setPeriod] = useState(category?.spending_limit_period || '')
  const [icon, setIcon] = useState(category?.icon || '')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [categories, setCategories] = useState([])

  useEffect(() => {
    listCategories()
      .then((data) => {
        // Exclude the node itself and its descendants as possible parents
        // (they would be cycles the backend rejects).
        let filtered = data
        if (category) {
          const ownPath = data.find((c) => c.id === category.id)?.path
          if (ownPath) {
            filtered = data.filter((c) => c.path !== ownPath && !c.path.startsWith(`${ownPath}/`))
          }
        }
        setCategories(filtered)
      })
      .catch(() => {})
  }, [category])

  const limitRequired = limit !== ''
  const limitValid =
    !limitRequired || (Number(limit) > 0 && (period === 'monthly' || period === 'weekly' || period === 'yearly'))
  const canSubmit = name.trim() !== '' && limitValid

  async function handleSubmit() {
    setError('')
    setSubmitting(true)
    const hasLimit = limit !== '' && Number(limit) > 0
    try {
      if (isEdit) {
        await onSaved({
          name: name.trim(),
          icon: icon || null,
          spending_limit: hasLimit ? limit : null,
          spending_limit_period: hasLimit ? period : null,
        })
      } else {
        await onSaved({
          name: name.trim(),
          icon: icon || null,
          parent_id: parentId || null,
          spending_limit: hasLimit ? limit : null,
          spending_limit_period: hasLimit ? period : null,
        })
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not save category.')
      setSubmitting(false)
    }
  }

  return (
    <Modal title={isEdit ? 'Edit category' : 'New category'} onClose={onClose}>
      <div className="cat-form">
        <div className="form-field">
          <label htmlFor="cat-name">Name</label>
          <input
            id="cat-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Groceries"
            autoFocus
          />
        </div>

        <div className="form-field">
          <label htmlFor="cat-icon">Icon</label>
          <EmojiPicker id="cat-icon" label="Category icon" value={icon} onChange={setIcon} />
        </div>

        {!isEdit && (
          <div className="form-field">
            <label htmlFor="cat-parent">Parent</label>
            <select id="cat-parent" value={parentId} onChange={(e) => setParentId(e.target.value)}>
              <option value="">None (new root)</option>
              {categories.map((c) => (
                <option key={c.id} value={c.id}>
                  {'\u00A0\u00A0'.repeat(c.level)}
                  {c.name}
                </option>
              ))}
            </select>
            <p className="cat-form__hint">
              Leaves that already hold spend are rejected (409) — they must stay leaves.
            </p>
          </div>
        )}

        <div className="form-row">
          <div className="form-field">
            <label htmlFor="cat-limit">Spending limit (₹)</label>
            <input
              id="cat-limit"
              type="number"
              step="0.01"
              min="0"
              value={limit}
              onChange={(e) => setLimit(e.target.value)}
              placeholder="Leave empty for none"
            />
          </div>
          <div className="form-field">
            <label htmlFor="cat-period">Period</label>
            <select
              id="cat-period"
              value={period}
              onChange={(e) => setPeriod(e.target.value)}
              disabled={limit === ''}
            >
              <option value="">None</option>
              {LIMIT_PERIODS.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {limit !== '' && !limitValid && (
          <p className="cat-form__hint cat-form__hint--error">
            A limit needs a period and an amount greater than 0.
          </p>
        )}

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
