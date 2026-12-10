import { useState } from 'react'
import CategoryPicker from './CategoryPicker.jsx'

const STATUS_OPTIONS = [
  { value: 'confirmed', label: 'Confirmed' },
  { value: 'pending_review', label: 'Pending review' },
  { value: 'discarded', label: 'Discarded' },
]

const EMPTY_FILTERS = {
  date_from: '',
  date_to: '',
  type: '',
  amount_min: '',
  amount_max: '',
  account_id: '',
  category_id: '',
  status: '',
  tag_ids: [],
  sort_by: 'date',
  sort_dir: 'desc',
}

function cleanFilters(filters) {
  const cleaned = { ...filters }
  for (const key of ['date_from', 'date_to', 'type', 'amount_min', 'amount_max', 'account_id', 'category_id', 'status']) {
    if (!cleaned[key]) delete cleaned[key]
  }
  if (!cleaned.tag_ids || cleaned.tag_ids.length === 0) delete cleaned.tag_ids
  return cleaned
}

export default function TransactionFilters({ accounts, categories, tags, filters, onApply, onReset }) {
  const [open, setOpen] = useState(false)
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [draft, setDraft] = useState({ ...EMPTY_FILTERS, ...filters })

  function toggle() {
    if (!open) setDraft({ ...EMPTY_FILTERS, ...filters })
    setOpen((prev) => !prev)
  }

  function set(field, value) {
    setDraft((prev) => ({ ...prev, [field]: value }))
  }

  function toggleTag(tagId) {
    setDraft((prev) => ({
      ...prev,
      tag_ids: prev.tag_ids.includes(tagId)
        ? prev.tag_ids.filter((id) => id !== tagId)
        : [...prev.tag_ids, tagId],
    }))
  }

  function apply() {
    onApply(cleanFilters(draft))
    setOpen(false)
  }

  function reset() {
    setDraft({ ...EMPTY_FILTERS })
    onReset()
    setOpen(false)
  }

  const activeCount =
    ['date_from', 'date_to', 'type', 'amount_min', 'amount_max', 'account_id', 'category_id', 'status'].filter(
      (key) => draft[key]
    ).length + draft.tag_ids.length

  return (
    <div className="txn-filters">
      <button
        type="button"
        className={`btn btn-secondary btn-block${activeCount > 0 ? ' txn-filters__toggle--active' : ''}`}
        onClick={toggle}
        aria-expanded={open}
      >
        <span>Filters{activeCount > 0 ? ` · ${activeCount}` : ''}</span>
        <span className="txn-filters__caret" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>

      {open && (
        <div className="txn-filters__panel glass animate-slide-up">
          <div className="txn-filters__group">
            <h3 className="txn-filters__group-title">Basic</h3>
            <div className="form-row">
              <div className="form-field">
                <label htmlFor="filter-date-from">From</label>
                <input
                  id="filter-date-from"
                  type="date"
                  value={draft.date_from}
                  onChange={(e) => set('date_from', e.target.value)}
                />
              </div>
              <div className="form-field">
                <label htmlFor="filter-date-to">To</label>
                <input
                  id="filter-date-to"
                  type="date"
                  value={draft.date_to}
                  onChange={(e) => set('date_to', e.target.value)}
                />
              </div>
            </div>
            <div className="form-field">
              <label htmlFor="filter-type">Type</label>
              <select id="filter-type" value={draft.type} onChange={(e) => set('type', e.target.value)}>
                <option value="">All</option>
                <option value="expense">Expense</option>
                <option value="income">Income</option>
                <option value="transfer">Transfer</option>
              </select>
            </div>
          </div>

          <button
            type="button"
            className="txn-filters__advanced-toggle"
            onClick={() => setShowAdvanced((prev) => !prev)}
          >
            <span>Advanced</span>
            <span aria-hidden="true">{showAdvanced ? '▾' : '▸'}</span>
          </button>

          {showAdvanced && (
            <div className="txn-filters__group">
              <div className="form-row">
                <div className="form-field">
                  <label htmlFor="filter-amount-min">Min amount</label>
                  <input
                    id="filter-amount-min"
                    type="number"
                    step="0.01"
                    min="0"
                    value={draft.amount_min}
                    onChange={(e) => set('amount_min', e.target.value)}
                    placeholder="0.00"
                  />
                </div>
                <div className="form-field">
                  <label htmlFor="filter-amount-max">Max amount</label>
                  <input
                    id="filter-amount-max"
                    type="number"
                    step="0.01"
                    min="0"
                    value={draft.amount_max}
                    onChange={(e) => set('amount_max', e.target.value)}
                    placeholder="0.00"
                  />
                </div>
              </div>
              <div className="form-field">
                <label htmlFor="filter-account">Account</label>
                <select id="filter-account" value={draft.account_id} onChange={(e) => set('account_id', e.target.value)}>
                  <option value="">All accounts</option>
                  {accounts.map((account) => (
                    <option key={account.id} value={account.id}>
                      {account.name}
                    </option>
                  ))}
                </select>
              </div>
              <div className="form-field">
                <span className="component-editor__label">Category</span>
                <CategoryPicker
                  categories={categories}
                  value={draft.category_id}
                  onChange={(categoryId) => set('category_id', categoryId)}
                  placeholder="All categories"
                />
              </div>
              <div className="form-field">
                <label htmlFor="filter-status">Status</label>
                <select id="filter-status" value={draft.status} onChange={(e) => set('status', e.target.value)}>
                  <option value="">All</option>
                  {STATUS_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </div>
              <div className="form-field">
                <span className="component-editor__label">Tags</span>
                <div className="tag-list">
                  {tags.map((tag) => (
                    <label key={tag.id} className="tag-option">
                      <input
                        type="checkbox"
                        checked={draft.tag_ids.includes(tag.id)}
                        onChange={() => toggleTag(tag.id)}
                      />
                      <span className="tag-option__dot" style={{ backgroundColor: tag.color }} />
                      {tag.name}
                    </label>
                  ))}
                  {tags.length === 0 && <span className="muted">No tags available.</span>}
                </div>
              </div>
              <div className="form-row">
                <div className="form-field">
                  <label htmlFor="filter-sort-by">Sort by</label>
                  <select id="filter-sort-by" value={draft.sort_by} onChange={(e) => set('sort_by', e.target.value)}>
                    <option value="date">Date</option>
                    <option value="amount">Amount</option>
                  </select>
                </div>
                <div className="form-field">
                  <label htmlFor="filter-sort-dir">Direction</label>
                  <select id="filter-sort-dir" value={draft.sort_dir} onChange={(e) => set('sort_dir', e.target.value)}>
                    <option value="desc">Newest first</option>
                    <option value="asc">Oldest first</option>
                  </select>
                </div>
              </div>
            </div>
          )}

          <div className="modal__actions">
            <button type="button" className="btn btn-secondary" onClick={reset}>
              Reset
            </button>
            <button type="button" className="btn btn-primary" onClick={apply}>
              Apply
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
