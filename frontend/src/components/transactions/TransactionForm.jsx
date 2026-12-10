import { useEffect, useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { createTransaction, getTransaction, updateTransaction } from '../../api/transactions.js'
import { getRates } from '../../api/currency.js'
import { useAuth } from '../../context/AuthContext.jsx'
import CurrencyPicker from '../ui/CurrencyPicker.jsx'
import SplitEditor from '../splits/SplitEditor.jsx'
import ComponentEditor from './ComponentEditor.jsx'
import { categoryKind, kindForType } from '../../utils/categoryKind.js'
import { formatMoney } from '../../utils/money.js'
import { dateKey } from '../../utils/format.js'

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
  const [date, setDate] = useState(transaction ? dateKey(transaction.date) : todayIso())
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
  const [componentsChanged, setComponentsChanged] = useState(false)
  // A transaction carrying splits cannot have its line items, total or type
  // changed (backend 409): net would flip back to gross.
  const hasSplits = Boolean(transaction?.splits?.length)
  // A settled split ledger-locks the transaction: amounts, rate and account
  // legs back a settlement transfer and cannot move (backend 409).
  const locked = Boolean(transaction?.splits?.some((s) => s.is_settled))
  const [tagIds, setTagIds] = useState(transaction?.tags?.map((t) => t.id) || [])
  const [notes, setNotes] = useState(transaction?.notes || '')
  const [created, setCreated] = useState(null)

  // R4: currency follows the account on the transaction's leg (expense ->
  // source, income -> destination, transfer -> source, destination must match).
  const { user } = useAuth()
  const defaultCurrency = user?.default_currency || 'INR'
  const legAccount = accounts.find(
    (a) => a.id === (type === 'income' ? destinationAccountId : sourceAccountId)
  )
  const currency = legAccount?.currency || transaction?.currency || defaultCurrency
  const foreign = currency !== defaultCurrency

  const [rate, setRate] = useState(transaction ? String(transaction.exchange_rate) : '')
  const [rateEdited, setRateEdited] = useState(false)
  const [rateInfo, setRateInfo] = useState({ loading: false, stale: false, error: '' })

  useEffect(() => {
    if (!foreign) {
      setRate('1')
      setRateEdited(false)
      setRateInfo({ loading: false, stale: false, error: '' })
      return undefined
    }
    // Editing without changing currency: keep the frozen historical rate.
    if (isEdit && currency === transaction.currency) {
      setRate(String(transaction.exchange_rate))
      return undefined
    }
    let cancelled = false
    setRateInfo({ loading: true, stale: false, error: '' })
    setRateEdited(false)
    getRates(currency)
      .then((data) => {
        if (cancelled) return
        const fetched = data.rates?.[defaultCurrency]
        if (fetched == null) {
          setRate('')
          setRateInfo({ loading: false, stale: false, error: 'No rate available. Enter an exchange rate.' })
        } else {
          setRate(String(fetched))
          setRateInfo({ loading: false, stale: Boolean(data.stale), error: '' })
        }
      })
      .catch(() => {
        if (cancelled) return
        setRate('')
        setRateInfo({ loading: false, stale: false, error: 'Rate unavailable. Enter an exchange rate.' })
      })
    return () => {
      cancelled = true
    }
  }, [currency, defaultCurrency]) // eslint-disable-line react-hooks/exhaustive-deps

  // Switching Expense/Income clears line items whose category is of the other kind.
  useEffect(() => {
    if (type === 'transfer' || categories.length === 0) return
    const kind = kindForType(type)
    const kindById = new Map(categories.map((cat) => [cat.id, categoryKind(cat.path)]))
    setComponents((prev) =>
      prev.some((c) => c.category_id && kindById.get(c.category_id) !== kind)
        ? prev.map((c) => (c.category_id && kindById.get(c.category_id) !== kind ? { ...c, category_id: null } : c))
        : prev
    )
  }, [type, categories])

  const rateValid = !foreign || Number(rate) > 0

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
  const destCurrencyOk =
    type !== 'transfer' ||
    !destinationAccountId ||
    accounts.find((a) => a.id === destinationAccountId)?.currency === legAccount?.currency
  const legsValid =
    sourceValid && destinationValid && sourceAccountId !== destinationAccountId && destCurrencyOk

  const step1Valid = description.trim().length > 0 && amountCents > 0 && legsValid && rateValid

  const componentsComplete =
    components.length > 0 && components.every((component) => component.category_id && toCents(component.amount) > 0)
  const sumMatches = sumCents === amountCents

  const step2Valid = type === 'transfer' ? legsValid : componentsComplete && sumMatches

  const canSubmit = step1Valid && step2Valid

  function handleComponentsChange(next) {
    setComponentsDirty(true)
    setComponentsChanged(true)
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
        description: description.trim(),
        total_amount: amount,
        currency,
        type,
        source_account_id: type === 'expense' || type === 'transfer' ? sourceAccountId : null,
        destination_account_id: type === 'income' || type === 'transfer' ? destinationAccountId : null,
        notes: notes.trim() || null,
        tag_ids: tagIds,
      }
      // The date goes only when it is new or the user changed it: an edit that leaves it alone keeps the
      // bank's time of day.
      if (!isEdit || date !== dateKey(transaction.date)) payload.date = `${date}T00:00:00`
      // On edit, send components only when the user actually changed them
      // (or the total/type, which the backend validates against them).
      const sendComponents =
        !isEdit ||
        componentsChanged ||
        amountCents !== toCents(transaction.total_amount) ||
        type !== transaction.type
      if (sendComponents) {
        payload.components =
          type === 'transfer'
            ? []
            : components.map((component) => ({
                category_id: component.category_id,
                amount: component.amount,
                description: component.description.trim() || null,
              }))
      }
      // Send exchange_rate only when the user typed one; otherwise the
      // backend resolves (create / currency change) or keeps the frozen rate.
      if (foreign && rateEdited && Number(rate) > 0) payload.exchange_rate = rate
      if (isEdit) {
        await updateTransaction(transaction.id, payload)
        onSaved()
      } else {
        const saved = await createTransaction(payload)
        if (type === 'transfer') onSaved()
        else setCreated(saved)
      }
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
  // The system Splits account is never a user-chosen leg. An existing settlement
  // transfer keeps its own Splits leg, and only in the picker for that very leg.
  const notSplitsExcept = (existingId) => (a) => a.type !== 'splits' || a.id === existingId
  const existingSourceLeg = type === 'income' ? transaction?.destination_account_id : transaction?.source_account_id
  const pickable = accounts.filter(notSplitsExcept(existingSourceLeg))
  const availableDestinationAccounts = accounts
    .filter(notSplitsExcept(transaction?.destination_account_id))
    .filter(
      (account) =>
        account.id !== sourceAccountId && (!legAccount || account.currency === legAccount.currency)
    )

  async function refreshCreated() {
    setCreated(await getTransaction(created.id))
  }

  if (created) {
    return (
      <Modal title="Transaction saved" onClose={onSaved}>
        <SplitEditor transaction={created} onChanged={refreshCreated} />
        <div className="modal__actions">
          <button type="button" className="btn btn-primary" onClick={onSaved}>
            Done
          </button>
        </div>
      </Modal>
    )
  }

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
            {locked && (
              <p className="txn-form__hint">
                This transaction has a settled split, so its amount, type, accounts and rate are locked. You
                can still edit the description, date, notes and tags.
              </p>
            )}
            <div className="txn-form__types">
              {TYPE_OPTIONS.map((option) => (
                <button
                  key={option.value}
                  type="button"
                  className={`txn-form__type${type === option.value ? ' txn-form__type--active' : ''}`}
                  disabled={hasSplits}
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
                disabled={hasSplits}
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
                <CurrencyPicker id="txn-currency" value={currency} readOnly />
              </div>
            </div>

            <div className="form-field">
              <label htmlFor="txn-account">{type === 'transfer' ? 'From account' : sourceLabel}</label>
              <select id="txn-account" disabled={locked} value={sourceAccount} onChange={(e) => setSourceAccount(e.target.value)}>
                <option value="">Select account</option>
                {pickable.map((account) => (
                  <option key={account.id} value={account.id}>
                    {account.name}
                  </option>
                ))}
              </select>
            </div>

            {foreign && (
              <div className="txn-rate">
                <label htmlFor="txn-rate">
                  Exchange rate ({currency} to {defaultCurrency})
                </label>
                <input
                  id="txn-rate"
                  disabled={locked}
                  type="number"
                  step="any"
                  min="0"
                  value={rate}
                  onChange={(e) => {
                    setRate(e.target.value)
                    setRateEdited(true)
                  }}
                  placeholder={rateInfo.loading ? 'Fetching rate…' : 'Enter rate'}
                />
                {rateInfo.stale && <span className="txn-rate__stale">Rate is stale (last cached value).</span>}
                {rateInfo.error && <span className="form-error">{rateInfo.error}</span>}
                {rateValid && amountCents > 0 && (
                  <span className="txn-rate__converted">
                    {formatMoney(amountCents / 100, currency)} ≈{' '}
                    {formatMoney((amountCents / 100) * Number(rate), defaultCurrency)}
                  </span>
                )}
              </div>
            )}
          </div>
        )}

        {step === 1 && (
          <div className="txn-form__step">
            {type === 'transfer' ? (
              <div className="form-field">
                <label htmlFor="txn-destination">To account</label>
                <select
                  id="txn-destination"
                  disabled={locked}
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
                <p className="txn-form__hint">Transfers need two accounts in the same currency ({currency}).</p>
              </div>
            ) : (
              <>
                {hasSplits ? (
                  <div className="component-editor">
                    <span className="component-editor__label">Line items</span>
                    {transaction.components.map((c) => (
                      <div key={c.id} className="txn-form__hint">
                        {c.category_name || 'Uncategorised'} · {formatMoney(c.amount, currency)}
                      </div>
                    ))}
                    <p className="txn-form__hint">
                      This transaction has splits. Remove its splits before changing its line items, amount or
                      type.
                    </p>
                  </div>
                ) : (
                  <ComponentEditor
                    categories={categories}
                    kind={kindForType(type)}
                    components={components}
                    onChange={handleComponentsChange}
                  />
                )}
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
            <button type="button" className="btn btn-secondary" onClick={prevStep}>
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
