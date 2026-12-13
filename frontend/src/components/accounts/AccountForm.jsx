import { useEffect, useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { createAccount, listSenders, removeSender, updateAccount } from '../../api/accounts.js'
import { ACCOUNT_TYPES } from './accountTypes.js'
import CurrencyPicker from '../ui/CurrencyPicker.jsx'
import EmojiPicker from '../ui/EmojiPicker.jsx'
import { shownIcon } from '../ui/emojiData.js'

const EMPTY_FORM = {
  name: '',
  type: 'bank',
  currency: 'INR',
  last_four_digits: '',
  client_id: '',
  other_last_fours: [],
  bank_name: '',
  opening_balance: '0.00',
  cash_kept: '0.00',
  icon: '',
}

export default function AccountForm({ account, initialLastFour = '', onClose, onSaved }) {
  const isEdit = Boolean(account)
  const [form, setForm] = useState({ ...EMPTY_FORM, last_four_digits: initialLastFour })
  const [error, setError] = useState('')
  const [otherDraft, setOtherDraft] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [senders, setSenders] = useState([])
  const isBrokerage = form.type === 'brokerage'

  useEffect(() => {
    if (!account) return
    setForm({
      name: account.name,
      type: account.type,
      currency: account.currency,
      last_four_digits: account.last_four_digits || '',
      client_id: account.client_id || '',
      other_last_fours: account.other_last_fours || [],
      bank_name: account.bank_name || '',
      opening_balance: account.opening_balance ?? '0.00',
      cash_kept: account.cash_kept ?? '0.00',
      icon: shownIcon(account.icon) || '',
    })
  }, [account])

  useEffect(() => {
    if (!account) return
    listSenders(account.id).then(setSenders, () => setSenders([]))
  }, [account])

  async function unlink(link) {
    setError('')
    try {
      await removeSender(account.id, link.id)
      setSenders((list) => list.filter((s) => s.id !== link.id))
    } catch {
      setError('Could not remove that sender.')
    }
  }

  function set(field, value) {
    setForm((prev) => ({ ...prev, [field]: value }))
  }

  function addOther() {
    const four = otherDraft.trim()
    if (!/^\d{4}$/.test(four)) {
      setError('Another card number is exactly 4 digits.')
      return
    }
    if (four === form.last_four_digits || form.other_last_fours.includes(four)) {
      setError('That number is already on this account.')
      return
    }
    if (form.other_last_fours.length >= 8) {
      setError('At most 8 other card numbers.')
      return
    }
    setError('')
    set('other_last_fours', [...form.other_last_fours, four])
    setOtherDraft('')
  }

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    let others = isBrokerage ? [] : form.other_last_fours
    const clientId = form.client_id.trim().toUpperCase()
    if (isBrokerage && clientId && !(/^[A-Z0-9]{4,16}$/.test(clientId) && /\d/.test(clientId))) {
      setError('Client ID is 4 to 16 letters or digits, with at least one digit.')
      return
    }
    if (!isBrokerage && otherDraft) {
      const four = otherDraft.trim()
      if (!/^\d{4}$/.test(four)) {
        setError('Finish or clear the other card number first (exactly 4 digits).')
        return
      }
      if (four === form.last_four_digits || others.includes(four)) {
        setError('That number is already on this account.')
        return
      }
      if (others.length >= 8) {
        setError('At most 8 other card numbers.')
        return
      }
      others = [...others, four]
    }
    if (!isBrokerage && !form.last_four_digits && others.length > 0) {
      setError('Remove the other card numbers first, or keep the main last 4 digits.')
      return
    }
    setSubmitting(true)
    try {
      const payload = {
        name: form.name.trim(),
        type: form.type,
        currency: form.currency,
        last_four_digits: form.last_four_digits || null,
        client_id: isBrokerage ? clientId || null : null,
        ...(isBrokerage ? {} : { other_last_fours: others }),
        bank_name: form.bank_name.trim() || null,
        opening_balance: form.opening_balance || '0.00',
        ...(form.type === 'cash' ? { cash_kept: form.cash_kept || '0.00' } : {}),
        icon: form.icon || null,
      }
      if (isEdit) {
        await updateAccount(account.id, payload)
      } else {
        await createAccount(payload)
      }
      onSaved()
    } catch (err) {
      const detail = err.response?.data?.detail
      setError(
        typeof detail === 'string'
          ? detail
          : Array.isArray(detail) && detail.length
            ? detail.map((d) => d.msg).join('; ')
            : 'Could not save account.',
      )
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
            <CurrencyPicker
              id="account-currency"
              value={form.currency}
              onChange={(c) => set('currency', c)}
              readOnly={isEdit}
            />
          </div>
        </div>

        {isBrokerage && (
          <>
            <label htmlFor="account-client-id">Client ID</label>
            <input
              id="account-client-id"
              value={form.client_id}
              onChange={(e) => set('client_id', e.target.value.replace(/[^a-zA-Z0-9]/g, '').toUpperCase().slice(0, 16))}
              maxLength={16}
              placeholder="AB1234"
              autoComplete="off"
            />
          </>
        )}

        <label htmlFor="account-last4">{isBrokerage ? 'Demat (BO ID) last 4 (optional)' : 'Last 4 digits'}</label>
        <input
          id="account-last4"
          value={form.last_four_digits}
          onChange={(e) => set('last_four_digits', e.target.value.replace(/\D/g, '').slice(0, 4))}
          maxLength={4}
          inputMode="numeric"
          placeholder="1234"
        />

        {!isBrokerage && (form.last_four_digits.length === 4 || form.other_last_fours.length > 0 || otherDraft) && (
          <>
            <label htmlFor="account-other-last4">Other card numbers on this bill</label>
            {form.other_last_fours.length > 0 && (
              <div className="chip-list">
                {form.other_last_fours.map((n) => (
                  <span className="chip" key={n}>
                    ••••{n}
                    <button
                      type="button"
                      className="chip__remove"
                      aria-label={`Remove ${n}`}
                      onClick={() => set('other_last_fours', form.other_last_fours.filter((x) => x !== n))}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
            <div className="chip-add">
              <input
                id="account-other-last4"
                value={otherDraft}
                onChange={(e) => setOtherDraft(e.target.value.replace(/\D/g, '').slice(0, 4))}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    addOther()
                  }
                }}
                maxLength={4}
                inputMode="numeric"
                placeholder="5678"
              />
              <button type="button" className="btn btn-secondary btn-sm" onClick={addOther}>
                Add
              </button>
            </div>
            <div className="form-hint">Add-on cards or other cards billed to this account.</div>
          </>
        )}

        {isEdit && (
          <>
            <label id="account-senders-label">Linked senders</label>
            {senders.length > 0 ? (
              <div className="chip-list" id="account-senders" role="group" aria-labelledby="account-senders-label">
                {senders.map((s) => (
                  <span className="chip" key={s.id}>
                    {s.kind === 'mail' ? 'Mail' : 'Text'} · {s.label}
                    <button
                      type="button"
                      className="chip__remove"
                      aria-label={`Remove sender ${s.label}`}
                      onClick={() => unlink(s)}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            ) : (
              <div className="form-hint" id="account-senders">No linked senders.</div>
            )}
            <div className="form-hint">
              Mail or texts from a linked sender that name no card or account number go to this account. Link one from
              Review when an item needs an account.
            </div>
          </>
        )}

        {(form.type === 'bank' || form.type === 'deposit') && (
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

        {form.type === 'cash' && (
          <>
            <label htmlFor="account-cash-kept">Cash kept on hand</label>
            <input
              id="account-cash-kept"
              type="number"
              step="0.01"
              min="0"
              value={form.cash_kept}
              onChange={(e) => set('cash_kept', e.target.value)}
              placeholder="0.00"
            />
            <div className="form-hint">
              Each month, cash you withdrew above this amount that you did not itemise is booked as spent.
            </div>
          </>
        )}

        <label htmlFor="account-icon">Icon</label>
        <EmojiPicker id="account-icon" label="Account icon" value={form.icon} onChange={(v) => set('icon', v)} />

        <div className="modal__actions">
          <button type="button" className="btn btn-secondary" onClick={onClose}>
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
