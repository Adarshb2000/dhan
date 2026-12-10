import { useEffect, useState } from 'react'
import { editTransaction } from '../../api/review.js'
import { dateKey } from '../../utils/format.js'
import ComponentEditor from '../transactions/ComponentEditor.jsx'
import '../transactions/Transactions.css'

// Inline edit of a pending transaction: reuses ComponentEditor (and through it
// CategoryPicker) from the transaction form; saves through POST /review/.../edit,
// which validates and confirms in one DB transaction.
export default function ReviewEditForm({ transaction, accounts, categories, tags, onSaved, onCancel, onDirtyChange }) {
  const income = transaction.type === 'income'
  const legKey = income ? 'destination_account_id' : 'source_account_id'
  const [amount, setAmount] = useState(String(transaction.total_amount))
  const [date, setDate] = useState(dateKey(transaction.date))
  const [description, setDescription] = useState(transaction.description)
  const [accountId, setAccountId] = useState(transaction[legKey] || '')
  const [components, setComponents] = useState(
    transaction.components.map((c) => ({
      category_id: c.category_id,
      amount: String(c.amount),
      description: c.description || '',
    })),
  )
  const [tagIds, setTagIds] = useState(transaction.tag_ids || [])
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  const cents = (v) => Math.round((Number(v) || 0) * 100)
  const sumMatches = components.reduce((acc, c) => acc + cents(c.amount), 0) === cents(amount)
  const valid =
    description.trim() && cents(amount) > 0 && accountId && components.length > 0 &&
    components.every((c) => c.category_id && cents(c.amount) > 0) && sumMatches

  // Unsaved edits: anything the user changed from what the server holds. Reported up so a bulk action
  // (Approve all) can warn before it throws them away.
  const dirty =
    description.trim() !== transaction.description ||
    cents(amount) !== cents(transaction.total_amount) ||
    date !== dateKey(transaction.date) ||
    accountId !== (transaction[legKey] || '') ||
    [...tagIds].sort().join(',') !== [...(transaction.tag_ids || [])].sort().join(',') ||
    components
      .map((c) => `${c.category_id}|${cents(c.amount)}|${(c.description || '').trim()}`)
      .sort()
      .join(';') !==
      transaction.components
        .map((c) => `${c.category_id}|${cents(c.amount)}|${(c.description || '').trim()}`)
        .sort()
        .join(';')
  useEffect(() => {
    onDirtyChange?.(dirty)
  }, [dirty]) // eslint-disable-line react-hooks/exhaustive-deps

  async function save() {
    setError('')
    setSaving(true)
    try {
      // Send only what changed: unchanged components must not be re-sent, or
      // the server would replace the rows and break a later unmerge.
      const payload = {}
      if (description.trim() !== transaction.description) payload.description = description.trim()
      if (cents(amount) !== cents(transaction.total_amount)) payload.total_amount = amount
      if (accountId !== (transaction[legKey] || '')) payload[legKey] = accountId
      const sig = (list) =>
        list
          .map((c) => `${c.category_id}|${cents(c.amount)}|${(c.description || '').trim()}`)
          .sort()
          .join(';')
      if (sig(components) !== sig(transaction.components)) {
        payload.components = components.map((c) => ({
          category_id: c.category_id,
          amount: c.amount,
          description: c.description.trim() || null,
        }))
      }
      const before = [...(transaction.tag_ids || [])].sort().join(',')
      if ([...tagIds].sort().join(',') !== before) payload.tag_ids = tagIds
      // Keep the stored time unless the user picked another day.
      if (date !== dateKey(transaction.date)) payload.date = `${date}T00:00:00`
      const account = accounts.find((a) => a.id === accountId)
      if (payload[legKey] && account && account.currency !== transaction.currency) payload.currency = account.currency
      await onSaved(await editTransaction(transaction.id, payload))
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not save.')
      setSaving(false)
    }
  }

  function toggleTag(id) {
    setTagIds((prev) => (prev.includes(id) ? prev.filter((t) => t !== id) : [...prev, id]))
  }

  return (
    <div className="review-edit">
      <div className="form-row">
        <div className="form-field">
          <label htmlFor={`re-amount-${transaction.id}`}>Amount</label>
          <input
            id={`re-amount-${transaction.id}`}
            type="number"
            step="0.01"
            min="0"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
          />
        </div>
        <div className="form-field">
          <label htmlFor={`re-date-${transaction.id}`}>Date</label>
          <input id={`re-date-${transaction.id}`} type="date" value={date} onChange={(e) => setDate(e.target.value)} />
        </div>
      </div>
      <div className="form-field">
        <label htmlFor={`re-desc-${transaction.id}`}>Description</label>
        <input
          id={`re-desc-${transaction.id}`}
          value={description}
          maxLength={500}
          onChange={(e) => setDescription(e.target.value)}
        />
      </div>
      <div className="form-field">
        <label htmlFor={`re-acct-${transaction.id}`}>{income ? 'Deposited to' : 'Paid from'}</label>
        <select id={`re-acct-${transaction.id}`} value={accountId} onChange={(e) => setAccountId(e.target.value)}>
          <option value="">Select account</option>
          {accounts
            .filter((a) => a.type !== 'splits' || a.id === transaction[legKey])
            .map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </div>
      <ComponentEditor categories={categories} kind={income ? 'income' : 'expense'} components={components} onChange={setComponents} />
      {!sumMatches && <p className="txn-form__hint">Items must add up to the amount.</p>}
      <div className="form-field">
        <span className="component-editor__label">Tags</span>
        <div className="tag-list">
          {tags.map((tag) => (
            <label key={tag.id} className="tag-option">
              <input type="checkbox" checked={tagIds.includes(tag.id)} onChange={() => toggleTag(tag.id)} />
              <span className="tag-option__dot" style={{ backgroundColor: tag.color }} />
              {tag.name}
            </label>
          ))}
        </div>
      </div>
      {error && <div className="form-error">{error}</div>}
      <div className="review-card__actions">
        <button type="button" className="btn btn-secondary" onClick={onCancel} disabled={saving}>
          Cancel
        </button>
        <button type="button" className="btn btn-primary" onClick={save} disabled={saving || !valid}>
          {saving ? 'Saving…' : 'Save and approve'}
        </button>
      </div>
    </div>
  )
}
