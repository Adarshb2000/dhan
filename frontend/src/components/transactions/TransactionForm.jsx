import { useEffect, useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { createTransaction, updateTransaction } from '../../api/transactions.js'
import ComponentEditor from './ComponentEditor.jsx'
import { formatMoney } from '../../utils/format.js'

const STEPS = ['Details', 'Split', 'Tags & notes']

const TYPE_OPTIONS = [
  { value: 'expense', label: 'Expense' },
  { value: 'income', label: 'Income' },
  { value: 'transfer', label: 'Transfer' },
]

function todayIso() {
  const now = new Date()
  const month = String(now.getMonth() + 1).padStart(2, '0')
  const day = String(now.getDate()).padStart(2, '0')
  return `${now.getFullYear()}-${month}-${day}`
}

function toCents(value) {
  return Math.round((Number(value) || 0) * 100)
}

export default function TransactionForm({ accounts, categories, tags, transaction, onClose, onSaved }) {
  const isEdit = Boolean(transaction)
  const [step, setStep] = useState(0)
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const [type, setType] = useState(transaction?.type || 'expense')
  const [amount, setAmount] = useState(transaction ? String(transaction.total_amount) : '')
  const [description, setDescription] = useState(transaction?.description || '')
  const [date, setDate] = useState(transaction ? String(transaction.date).slice(0, 10) : todayIso())
  const [currency] = useState(transaction?.currency || 'INR')
  const [sourceAccountId, setSourceAccountId] = useState(transaction?.source_account_id || '')
  const [destinationAccountId, setDestinationAccountId] = useState(
    transaction?.destination_account_id || ''
  )
  const [components, setComponents] = useState(
    transaction?.components?.length
      ? transaction.components.map((c) => ({
          category_id: c.category_id,
          amount: String(c.amount),
          description: c.description || '',
        }))
      : [{ category_id: null, amount: transaction ? String(transaction.total_amount) : '', description: '' }]
  )
  const [componentsDirty, setComponentsDirty] = useState(Boolean(transaction))
  const [tagIds, setTagIds] = useState(transaction?.tags?.map((t) => t.id) || [])
  const [notes, setNotes] = useState(transaction?.notes || '')

  useEffect(() => {
    if (componentsDirty || components.length !== 1) return
    setComponents([{ category_id: null, amount, description: '' }])
  }, [amount, componentsDirty, components.length])

  const amountCents = toCents(amount)
  const sumCents = components.reduce((acc, component) => acc + toCents(component.amount), 0)

  const sourceValid =
    type === 'expense' ? Boolean(sourceAccountId) : type === 'income' ? true : Boolean(sourceAccountId)
  const destinationValid =
    type === 'income' ? Boolean(destinationAccountId) : type === 'transfer' ? Boolean(destinationAccountId) : true
  const legsValid = sourceValid && destinationValid && sourceAccountId !== destinationAccountId

  const step1Valid = description.trim().length > 0 && amountCents > 0 && legsValid

  const componentsComplete =
    components.length > 0 && components.every((component) => component.category_id && toCents(component.amount) > 0)
  const sumMatches = sumCents === amountCents

  const step2Valid = type === 'transfer' ? legsValid : componentsComplete && sumMatches

  const canSubmit = step1Valid && step2Valid

  function handleComponentsChange(next) {
    setComponentsDirty(true)
    setComponents(next)
  }

  function toggleTag(tagId) {
    setTagIds((prev) =>
      prev.includes(tagId) ? prev.filter((id) => id !== tagId) : [...prev, tagId]
    )
  }

  async function handleSubmit() {
    setError('')
    setSubmitting(true)
    try {
      const payload = {
        date: `${date}T00:00:00`,
        description: description.trim(),
        total_amount: amount,
        currency,
        type,
        source_account_id: type === 'expense' || type === 'transfer' ? sourceAccountId : null,
        destination_account_id: type === 'income' || type === 'transfer' ? destinationAccountId : null,
        notes: notes.trim() || null,
        components:
          type === 'transfer'
            ? []
            : components.map((component) => ({
                category_id: component.category_id,
                amount: component.amount,
                description: component.description.trim() || null,
              })),
        tag_ids: tagIds,
      }
      if (isEdit) {
        await updateTransaction(transaction.id, payload)
      } else {
        await createTransaction(payload)
      }
      onSaved()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not save transaction.')
    } finally {
      setSubmitting(false)
    }
  }

  function nextStep() {
    setStep((prev) => Math.min(prev + 1, STEPS.length - 1))
  }

  function prevStep() {
    setStep((prev) => Math.max(prev - 1, 0))
  }

  const sourceLabel = type === 'income' ? 'Deposited to' : 'Paid from'
  const sourceAccount = type === 'income' ? destinationAccountId : sourceAccountId
  const setSourceAccount = type === 'income' ? setDestinationAccountId : setSourceAccountId
  const availableDestinationAccounts = accounts.filter((account) => account.id !== sourceAccountId)

  return (
    <Modal title={isEdit ? 'Edit transaction' : 'New transaction'} onClose={onClose}>
      <div className="txn-form">
        <div className="txn-form__steps" aria-label="Form steps">
          {STEPS.map((label, index) => (
            <div
              key={label}
              className={`txn-form__steps-item${index <= step ? ' txn-form__steps-item--active' : ''}`}
            >
              {label}
            </div>
          ))}
        </div>

        {step === 0 && (
          <div className="txn-form__step">
            <div className="txn-form__types">
              {TYPE_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  type="button"
                  className={`txn-form__type${type === option.value ? ' txn-form__type--active' : ''}`}
                  onClick={() => setType(option.value)}
                >
                  {option.label}
                </button>
              ))}
            </div>

            <div className="form-field">
              <label htmlFor="txn-amount">Amount</label>
              <input
                id="txn-amount"
                type="number"
                step="0.01"
                min="0"
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
                placeholder="0.00"
                autoFocus
              />
            </div>

            <div className="form-field">
              <label htmlFor="txn-desc">Description</label>
              <input
                id="txn-desc"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                maxLength={500}
                placeholder="Lunch at Cafe"
              />
            </div>

            <div className="form-row">
              <div className="form-field">
                <label htmlFor="txn-date">Date</label>
                <input
                  id="txn-date"
                  type="date"
                  value={date}
                  onChange={(e) => setDate(e.target.value)}
                  required
                />
              </div>
              <div className="form-field">
                <label htmlFor="txn-currency">Currency</label>
                <input id="txn-currency" value={currency} disabled />
              </div>
            </div>

            <div className="form-field">
              <label htmlFor="txn-account">{type === 'transfer' ? 'From account' : sourceLabel}</label>
              <select id="txn-account" value={sourceAccount} onChange={(e) => setSourceAccount(e.target.value)}>
                <option value="">Select account</option>
                {accounts.map((account) => (
                  <option key={account.id} value={account.id}>
                    {account.name}
                  </option>
                ))}
              </select>
            </div>
          </div>
        )}

        {step === 1 && (
          <div className="txn-form__step">
            {type === 'transfer' ? (
              <div className="form-field">
                <label htmlFor="txn-destination">To account</label>
                <select
                  id="txn-destination"
                  value={destinationAccountId}
                  onChange={(e) => setDestinationAccountId(e.target.value)}
                >
                  <option value="">Select destination</option>
                  {availableDestinationAccounts.map((account) => (
                    <option key={account.id} value={account.id}>
                      {account.name}
                    </option>
                  ))}
                </select>
                {sourceAccountId === destinationAccountId && (
                  <p className="txn-form__hint">Source and destination must differ.</p>
                )}
              </div>
            ) : (
              <>
                <ComponentEditor
                  categories={categories}
                  components={components}
                  onChange={handleComponentsChange}
                />
                <div
                  className={`txn-form__sum${sumMatches ? ' txn-form__sum--ok' : ' txn-form__sum--bad'}`}
                >
                  {sumMatches
                    ? `Components match the total (${formatMoney(sumCents / 100, currency)}).`
                    : `Components total ${formatMoney(sumCents / 100, currency)} of ${formatMoney(
                        amountCents / 100,
                        currency
                      )} — keep editing to match.`}
                </div>
              </>
            )}
          </div>
        )}

        {step === 2 && (
          <div className="txn-form__step">
            <div className="form-field">
              <span className="component-editor__label">Tags</span>
              <div className="tag-list">
                {tags.map((tag) => (
                  <label key={tag.id} className="tag-option">
                    <input
                      type="checkbox"
                      checked={tagIds.includes(tag.id)}
                      onChange={() => toggleTag(tag.id)}
                    />
                    <span className="tag-option__dot" style={{ backgroundColor: tag.color }} />
                    {tag.name}
                  </label>
                ))}
                {tags.length === 0 && <span className="muted">No tags available.</span>}
              </div>
            </div>

            <div className="form-field">
              <label htmlFor="txn-notes">Notes</label>
              <textarea
                id="txn-notes"
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
                rows={3}
                placeholder="Optional notes"
              />
            </div>

            {error && <div className="form-error">{error}</div>}

            {!canSubmit && (
              <p className="txn-form__hint">Check the previous steps — some details are incomplete.</p>
            )}
          </div>
        )}

        <div className="modal__actions">
          {step > 0 && (
            <button type="button" className="btn btn-ghost" onClick={prevStep}>
              Back
            </button>
          )}
          {step < STEPS.length - 1 ? (
            <button
              type="button"
              className="btn btn-primary"
              onClick={nextStep}
              disabled={step === 0 ? !step1Valid : !step2Valid}
            >
              Next
            </button>
          ) : (
            <button
              type="button"
              className="btn btn-primary"
              onClick={handleSubmit}
              disabled={submitting || !canSubmit}
            >
              {submitting ? 'Saving…' : isEdit ? 'Save changes' : 'Create'}
            </button>
          )}
        </div>
      </div>
    </Modal>
  )
}
