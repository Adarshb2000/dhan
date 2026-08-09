import { useEffect, useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { createAccount, updateAccount } from '../../api/accounts.js'
import { ACCOUNT_TYPES } from './accountTypes.js'

const CURRENCIES = ['INR', 'USD', 'EUR', 'GBP', 'JPY', 'AED', 'SGD', 'AUD', 'CAD']

const EMPTY_FORM = {
  name: '',
  type: 'bank',
  currency: 'INR',
  last_four_digits: '',
  bank_name: '',
  opening_balance: '0.00',
  icon: '',
}

export default function AccountForm({ account, onClose, onSaved }) {
  const isEdit = Boolean(account)
  const [form, setForm] = useState(EMPTY_FORM)
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    if (!account) return
    setForm({
      name: account.name,
      type: account.type,
      currency: account.currency,
      last_four_digits: account.last_four_digits || '',
      bank_name: account.bank_name || '',
      opening_balance: account.opening_balance ?? '0.00',
      icon: account.icon || '',
    })
  }, [account])

  function set(field, value) {
    setForm((prev) => ({ ...prev, [field]: value }))
  }

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setSubmitting(true)
    try {
      const payload = {
        name: form.name.trim(),
        type: form.type,
        currency: form.currency,
        last_four_digits: form.last_four_digits || null,
        bank_name: form.bank_name.trim() || null,
        opening_balance: form.opening_balance || '0.00',
        icon: form.icon.trim() || null,
      }
      if (isEdit) {
        await updateAccount(account.id, payload)
      } else {
        await createAccount(payload)
      }
      onSaved()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not save account.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal title={isEdit ? 'Edit account' : 'New account'} onClose={onClose}>
      <form className="account-form" onSubmit={handleSubmit}>
        {error && <div className="form-error">{error}</div>}

        <label htmlFor="account-name">Name</label>
        <input
          id="account-name"
          value={form.name}
          onChange={(e) => set('name', e.target.value)}
          maxLength={100}
          placeholder="HDFC Savings"
          required
          autoFocus
        />

        <div className="form-row">
          <div className="form-field">
            <label htmlFor="account-type">Type</label>
            <select id="account-type" value={form.type} onChange={(e) => set('type', e.target.value)}>
              {ACCOUNT_TYPES.map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
          </div>
          <div className="form-field">
            <label htmlFor="account-currency">Currency</label>
            <select id="account-currency" value={form.currency} onChange={(e) => set('currency', e.target.value)}>
              {CURRENCIES.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </div>
        </div>

        <label htmlFor="account-last4">Last 4 digits</label>
        <input
          id="account-last4"
          value={form.last_four_digits}
          onChange={(e) => set('last_four_digits', e.target.value.replace(/\D/g, '').slice(0, 4))}
          maxLength={4}
          inputMode="numeric"
          placeholder="1234"
        />

        {form.type === 'bank' && (
          <>
            <label htmlFor="account-bank">Bank name</label>
            <input
              id="account-bank"
              value={form.bank_name}
              onChange={(e) => set('bank_name', e.target.value)}
              maxLength={100}
              placeholder="HDFC Bank"
            />
          </>
        )}

        {!isEdit && (
          <>
            <label htmlFor="account-opening">Opening balance</label>
            <input
              id="account-opening"
              type="number"
              step="0.01"
              min="0"
              value={form.opening_balance}
              onChange={(e) => set('opening_balance', e.target.value)}
              placeholder="0.00"
            />
          </>
        )}

        <label htmlFor="account-icon">Icon</label>
        <input
          id="account-icon"
          value={form.icon}
          onChange={(e) => set('icon', e.target.value)}
          maxLength={50}
          placeholder="Optional icon label"
        />

        <div className="modal__actions">
          <button type="button" className="btn btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={submitting}>
            {submitting ? 'Saving…' : isEdit ? 'Save' : 'Create'}
          </button>
        </div>
      </form>
    </Modal>
  )
}
