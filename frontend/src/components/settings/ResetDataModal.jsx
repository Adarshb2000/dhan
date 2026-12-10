import { useState } from 'react'
import { resetData } from '../../api/auth.js'
import Modal from '../ui/Modal.jsx'

const GOES = [
  'Transactions, and the receipts, splits and tags links on them',
  'Everything in Review and Processing',
  'Statement, old mail and holdings imports, and the files you uploaded',
  'Mail in your Inbox',
  'Holdings and budgets',
]
const STAYS = [
  'Your login and sessions',
  'Accounts, with the opening balances you set',
  'Categories and tags',
  'Your mail address and settings',
  'Saved PDF passwords and PAN',
]

function errorText(err) {
  const status = err.response?.status
  if (status === 403) return 'That password is not right.'
  if (status === 429) return 'Too many wrong tries. Wait a while and try again.'
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : 'Could not clear your data. Nothing was deleted.'
}

// Reset data: the user types their password, then RESET. Nothing is sent until both are given.
export default function ResetDataModal({ onClose, onDone }) {
  const [password, setPassword] = useState('')
  const [word, setWord] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const ready = password.length > 0 && word === 'RESET'

  async function submit(e) {
    e.preventDefault()
    if (!ready || busy) return
    setBusy(true)
    setError('')
    try {
      await resetData(password)
      onDone()
    } catch (err) {
      setError(errorText(err))
      setBusy(false)
    }
  }

  return (
    <Modal title="Reset data" onClose={busy ? () => {} : onClose}>
      <form onSubmit={submit} className="settings-form">
        <p className="settings-hint">This cannot be undone. It starts you over with an empty account.</p>

        <div>
          <h3 className="reset-list__title reset-list__title--goes">What goes</h3>
          <ul className="reset-list">
            {GOES.map((t) => (
              <li key={t}>{t}</li>
            ))}
          </ul>
        </div>
        <div>
          <h3 className="reset-list__title">What stays</h3>
          <ul className="reset-list">
            {STAYS.map((t) => (
              <li key={t}>{t}</li>
            ))}
          </ul>
        </div>

        <div className="form-field">
          <label htmlFor="reset-pw">Your password</label>
          <input
            id="reset-pw"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>
        <div className="form-field">
          <label htmlFor="reset-word">Type RESET to confirm</label>
          <input
            id="reset-word"
            autoComplete="off"
            autoCapitalize="characters"
            spellCheck={false}
            value={word}
            onChange={(e) => setWord(e.target.value)}
          />
        </div>

        {error && (
          <p role="alert" className="upload-error">
            {error}
          </p>
        )}

        <div className="modal__actions">
          <button type="button" className="btn btn-secondary" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button type="submit" className="btn btn-danger btn-danger--solid" disabled={!ready || busy}>
            {busy ? 'Clearing…' : 'Reset my data'}
          </button>
        </div>
      </form>
    </Modal>
  )
}
