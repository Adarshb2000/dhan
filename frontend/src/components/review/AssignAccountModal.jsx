import { useState } from 'react'
import Modal from '../ui/Modal.jsx'

// The accounts a sender's messages can move money in (the server refuses any other kind).
const LINKABLE = ['wallet', 'bank', 'credit_card']

// Phase 22.18: pick the account for many "Needs account" items. Nothing is booked until the owner presses Assign.
// Phase 22.21: for a mail sender's group, "Always use this account" also links the sender (off unless ticked).
export default function AssignAccountModal({ title, count, accounts, busy, linkLabel = null, onConfirm, onClose }) {
  const options = (accounts || []).filter((a) => a.is_active !== false && LINKABLE.includes(a.type))
  const [accountId, setAccountId] = useState('')
  const [always, setAlways] = useState(false)
  return (
    <Modal title={title} onClose={() => !busy && onClose()}>
      <p>
        Book {count} {count === 1 ? 'item' : 'items'} to one account. They count towards its balance and spending. Any that
        look like a transaction you already have go to Duplicates for you to check.
      </p>
      {options.length === 0 ? (
        <p className="settings-hint">Add a wallet, bank or card account first.</p>
      ) : (
        <div className="form-field">
          <label htmlFor="assign-account">Account</label>
          <select id="assign-account" value={accountId} onChange={(e) => setAccountId(e.target.value)} disabled={busy}>
            <option value="">Choose an account</option>
            {options.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </select>
        </div>
      )}
      {linkLabel && options.length > 0 && (
        <label className="assign-always" htmlFor="assign-always">
          <input id="assign-always" type="checkbox" checked={always} disabled={busy} onChange={(e) => setAlways(e.target.checked)} />
          <span>Always use this account for mail from {linkLabel}</span>
        </label>
      )}
      <div className="modal__actions">
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={onClose}>
          Cancel
        </button>
        <button
          type="button"
          className="btn btn-primary"
          disabled={busy || !accountId}
          onClick={() => onConfirm(accountId, Boolean(linkLabel) && always)}
        >
          {busy ? 'Assigning…' : `Assign ${count}`}
        </button>
      </div>
    </Modal>
  )
}
