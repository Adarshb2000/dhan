import { useCallback, useEffect, useState } from 'react'
import { addSecret, deleteSecret, listSecrets } from '../../api/secrets.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'

const PAN_PATTERN = '[A-Za-z]{5}[0-9]{4}[A-Za-z]'

function AddForm({ kind, title, hint, defaultLabel, disabled, onAdded }) {
  const toast = useToast()
  const [label, setLabel] = useState(defaultLabel)
  const [value, setValue] = useState('')
  const [saving, setSaving] = useState(false)
  const isPan = kind === 'pan'

  async function submit(e) {
    e.preventDefault()
    setSaving(true)
    try {
      const saved = await addSecret({ kind, label: label.trim(), value: isPan ? value.trim().toUpperCase() : value })
      setValue('')
      toast.success('Saved')
      if (saved.unlocked_documents > 0) toast.success(`Opened ${saved.unlocked_documents} waiting ${saved.unlocked_documents === 1 ? 'document' : 'documents'}`)
      onAdded()
    } catch (err) {
      toast.fromError(err, 'Could not save.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <form onSubmit={submit} className="settings-form" autoComplete="off">
      <h3 className="settings-subtitle">{title}</h3>
      <div className="form-field">
        <label htmlFor={`sec-label-${kind}`}>Label</label>
        <input id={`sec-label-${kind}`} value={label} maxLength={60} required onChange={(e) => setLabel(e.target.value)} />
      </div>
      <div className="form-field">
        <label htmlFor={`sec-value-${kind}`}>{isPan ? 'PAN' : 'Password'}</label>
        <input
          id={`sec-value-${kind}`}
          type="password"
          autoComplete="new-password"
          spellCheck={false}
          value={value}
          required
          maxLength={isPan ? 10 : 128}
          pattern={isPan ? PAN_PATTERN : undefined}
          onChange={(e) => setValue(e.target.value)}
        />
        <p className="settings-hint">{hint}</p>
      </div>
      <button type="submit" className="btn btn-primary" disabled={disabled || saving || !value || !label.trim()}>
        {saving ? 'Saving…' : isPan ? 'Add PAN' : 'Add PDF password'}
      </button>
    </form>
  )
}

export default function DocumentPasswords() {
  const toast = useToast()
  const [data, setData] = useState(null)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      setData(await listSecrets())
      setError('')
    } catch {
      setError('Could not load your saved passwords.')
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  async function remove(id) {
    try {
      await deleteSecret(id)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not delete.')
    }
  }

  const disabled = data ? !data.secrets_enabled : true

  return (
    <>
      <p className="settings-hint">
        Used to open password-protected statements. Passwords are stored encrypted and are never shown again. If you
        do not save one, you are asked each time.
      </p>
      {error && <div className="form-error">{error}</div>}
      {data && !data.secrets_enabled && (
        <div className="form-error" role="status">
          Remembering passwords is disabled: SECRETS_KEY is not set on the server. You can still enter a password
          each time a statement needs one.
        </div>
      )}
      {data && data.items.length > 0 && (
        <ul className="secret-list">
          {data.items.map((s) => (
            <li key={s.id} className="settings-row">
              <span>
                {s.label} <span className="settings-hint">({s.kind === 'pan' ? 'PAN' : 'PDF password'} {s.hint})</span>
                <br />
                <span className="settings-hint">
                  {s.last_used_at ? `Last used ${formatDate(s.last_used_at)}` : 'Never used'}
                </span>
              </span>
              <button type="button" className="btn btn-secondary" onClick={() => remove(s.id)}>
                Delete
              </button>
            </li>
          ))}
        </ul>
      )}
      <AddForm
        kind="pan"
        title="Add PAN"
        defaultLabel="My PAN"
        hint="Most statements use your PAN in capitals as the password."
        disabled={disabled}
        onAdded={load}
      />
      <AddForm
        kind="pdf_password"
        title="Add PDF password"
        defaultLabel=""
        hint="For a credit-card statement, an insurance PDF or any other locked file. Give each one its own label. You can add as many as you need."
        disabled={disabled}
        onAdded={load}
      />
    </>
  )
}
