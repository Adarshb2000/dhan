import { useState } from 'react'
import { getImport, unlockImport } from '../../api/investments.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'

const SOURCE_LABEL = { email_statement: 'Email statement', email_cas: 'Email CAS' }

function errorText(err, fallback) {
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

function UnlockRow({ item, onChanged }) {
  const toast = useToast()
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit(e) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      await unlockImport(item.id, { password, remember })
      setPassword('')
      toast.success('Statement unlocked')
      onChanged()
    } catch (err) {
      setError(errorText(err, 'Could not unlock this statement.'))
      setBusy(false)
    }
  }

  return (
    <form className="statement glass" onSubmit={submit} autoComplete="off">
      <span className="statement__title">{item.email_subject || item.filename}</span>
      <span className="statement__meta">Locked PDF · {item.filename}</span>
      {error && <div className="form-error" role="alert">{error}</div>}
      <label htmlFor={`unlock-${item.id}`}>PDF password (often your PAN in capitals)</label>
      <input
        id={`unlock-${item.id}`}
        type="password"
        autoComplete="new-password"
        spellCheck={false}
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        required
      />
      <label className="statement__remember">
        <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} /> Remember for future
        statements
      </label>
      <button type="submit" className="btn btn-primary" disabled={busy || !password}>
        {busy ? 'Unlocking…' : 'Unlock'}
      </button>
    </form>
  )
}

export default function StatementsToReview({ imports, accounts, onOpen, onChanged }) {
  const toast = useToast()
  const [opening, setOpening] = useState(null)
  const shown = imports.filter((i) => i.status === 'pending_review' || i.status === 'needs_password')
  if (shown.length === 0) return null

  async function open(item) {
    setOpening(item.id)
    try {
      onOpen(await getImport(item.id))
    } catch (err) {
      toast.fromError(err, 'Could not open this statement.')
    } finally {
      setOpening(null)
    }
  }

  return (
    <section aria-label="Statements to review">
      <h2 className="dash__title">Statements to review</h2>
      <div className="statements">
        {shown.map((item) =>
          item.status === 'needs_password' ? (
            <UnlockRow key={item.id} item={item} onChanged={onChanged} />
          ) : (
            <div key={item.id} className="statement glass">
              <span className="statement__title">{item.email_subject || item.filename}</span>
              <span className="statement__meta">
                {SOURCE_LABEL[item.source] || item.source}
                {item.section_label ? ` · ${item.section_label}` : ''} · {item.row_count} holdings · as of{' '}
                {formatDate(item.as_of)}
                {item.account_id
                  ? ` · ${accounts.find((a) => a.id === item.account_id)?.name || 'account'}`
                  : ' · account not matched'}
              </span>
              <button type="button" className="btn btn-primary" disabled={opening === item.id} onClick={() => open(item)}>
                Review
              </button>
            </div>
          ),
        )}
      </div>
    </section>
  )
}
