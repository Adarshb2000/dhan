import { useEffect, useState } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import { completeSetup, updateProfile } from '../api/auth.js'
import { addSecret, listSecrets } from '../api/secrets.js'
import { useAuth } from '../context/AuthContext.jsx'
import { useToast } from '../context/ToastContext.jsx'
import './Auth.css'

const PAN_PATTERN = '[A-Za-z]{5}[0-9]{4}[A-Za-z]'

let nextRowId = 1
const newRow = () => ({ id: nextRowId++, label: '', value: '', error: '' })

function errorText(err, fallback) {
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

// Shown once after the first sign-in. Everything is optional; Skip finishes it.
export default function Setup() {
  const { user, updateUser } = useAuth()
  const navigate = useNavigate()
  const toast = useToast()
  const [name, setName] = useState(user?.name || '')
  const [dob, setDob] = useState(user?.date_of_birth || '')
  const [pan, setPan] = useState('')
  const [rows, setRows] = useState([newRow()])
  const [secrets, setSecrets] = useState(null) // { secrets_enabled, items } once loaded
  const [panError, setPanError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const [loadFailed, setLoadFailed] = useState(false)

  function loadSecrets() {
    setLoadFailed(false)
    listSecrets()
      .then(setSecrets)
      .catch(() => setLoadFailed(true))
  }

  useEffect(() => {
    loadSecrets()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  if (user?.must_change_password) return <Navigate to="/change-credentials" replace />
  if (user?.setup_completed) return <Navigate to="/" replace />

  const storageOn = secrets ? secrets.secrets_enabled : false
  const savedPan = secrets?.items.find((s) => s.kind === 'pan')
  const savedPasswords = secrets?.items.filter((s) => s.kind === 'pdf_password') || []

  function setRow(id, patch) {
    setRows((rs) => rs.map((r) => (r.id === id ? { ...r, ...patch } : r)))
  }

  async function finish() {
    const me = await completeSetup()
    updateUser(me)
    navigate('/', { replace: true })
  }

  async function skip() {
    setBusy(true)
    setError('')
    try {
      await finish()
    } catch (err) {
      setError(errorText(err, 'Could not finish. Try again.'))
      setBusy(false)
    }
  }

  async function save(e) {
    e.preventDefault()
    setBusy(true)
    setError('')
    setPanError('')
    let failed = false
    let opened = 0
    try {
      const cleanName = name.trim()
      const changed = {}
      if (cleanName && cleanName !== user.name) changed.name = cleanName
      if (dob && dob !== user.date_of_birth) changed.date_of_birth = dob
      if (Object.keys(changed).length) updateUser(await updateProfile(changed))

      if (storageOn) {
        const panValue = pan.trim().toUpperCase()
        if (panValue && !savedPan) {
          try {
            const saved = await addSecret({ kind: 'pan', label: 'My PAN', value: panValue })
            opened += saved.unlocked_documents || 0
            setPan('')
          } catch (err) {
            setPanError(errorText(err, 'Could not save the PAN.'))
            failed = true
          }
        }
        // Rows saved here leave the form, so a retry never saves them twice.
        for (const row of rows) {
          if (!row.value) continue
          const label = row.label.trim()
          if (!label) {
            setRow(row.id, { error: 'Add a label for this password.' })
            failed = true
            continue
          }
          try {
            const saved = await addSecret({ kind: 'pdf_password', label, value: row.value })
            opened += saved.unlocked_documents || 0
            setRows((rs) => rs.filter((r) => r.id !== row.id))
          } catch (err) {
            setRow(row.id, { error: errorText(err, 'Could not save this password.') })
            failed = true
          }
        }
        try {
          setSecrets(await listSecrets())
        } catch {
          /* the list is only for display */
        }
      }
      if (opened > 0) toast.success(`Opened ${opened} waiting ${opened === 1 ? 'document' : 'documents'}`)
      if (failed) {
        setBusy(false)
        return
      }
      await finish()
    } catch (err) {
      setError(errorText(err, 'Could not save. Check the values and try again.'))
      setBusy(false)
    }
  }

  return (
    <div className="auth-page">
      <form className="auth-card setup-card glass animate-slide-up" onSubmit={save} autoComplete="off">
        <h1 className="auth-title">
          Set up <span className="accent-text">Paisa</span>
        </h1>
        <p className="setup-hint">
          These are tried automatically to open password-protected bank statements and receipts. Your PAN and
          passwords are stored encrypted on this server. You can change all of this later in Settings, under
          Document passwords.
        </p>

        {error && <div className="auth-error">{error}</div>}

        <div className="setup-section">
          <h2>About you</h2>
          <label htmlFor="setup-name">Full name</label>
          <input id="setup-name" value={name} maxLength={100} onChange={(e) => setName(e.target.value)} autoComplete="name" />
          <label htmlFor="setup-dob">Date of birth</label>
          <input id="setup-dob" type="date" value={dob} onChange={(e) => setDob(e.target.value)} autoComplete="bday" />
        </div>

        {loadFailed && (
          <div className="setup-section">
            <p className="setup-field-error" role="alert">
              Could not load saved passwords.
            </p>
            <button type="button" className="btn btn-secondary" onClick={loadSecrets}>
              Retry
            </button>
          </div>
        )}

        {secrets && !storageOn && (
          <p className="setup-hint">Saving a PAN or passwords is turned off on this server.</p>
        )}

        {storageOn && (
          <>
            <div className="setup-section">
              <h2>PAN</h2>
              {savedPan ? (
                <p className="setup-hint">PAN saved ({savedPan.hint}).</p>
              ) : (
                <>
                  <label htmlFor="setup-pan">PAN</label>
                  <input
                    id="setup-pan"
                    type="password"
                    value={pan}
                    maxLength={10}
                    pattern={PAN_PATTERN}
                    spellCheck={false}
                    autoCapitalize="characters"
                    autoComplete="off"
                    aria-describedby={panError ? 'setup-pan-error' : undefined}
                    onChange={(e) => setPan(e.target.value)}
                  />
                  {panError && (
                    <div id="setup-pan-error" className="setup-field-error" role="alert">
                      {panError}
                    </div>
                  )}
                </>
              )}
            </div>

            <div className="setup-section">
              <h2>Document passwords</h2>
              <p className="setup-hint">
                For example, a credit-card statement password or an insurance PDF password. Add as many as you like.
              </p>
              {savedPasswords.length > 0 && (
                <ul className="setup-hint">
                  {savedPasswords.map((s) => (
                    <li key={s.id}>
                      {s.label} ({s.hint})
                    </li>
                  ))}
                </ul>
              )}
              {rows.map((row, i) => (
                <div key={row.id} className="setup-row">
                  <label htmlFor={`setup-label-${row.id}`}>Label {i + 1}</label>
                  <input
                    id={`setup-label-${row.id}`}
                    value={row.label}
                    maxLength={60}
                    placeholder="HDFC credit card"
                    onChange={(e) => setRow(row.id, { label: e.target.value, error: '' })}
                  />
                  <label htmlFor={`setup-pw-${row.id}`}>Password {i + 1}</label>
                  <input
                    id={`setup-pw-${row.id}`}
                    type="password"
                    value={row.value}
                    maxLength={128}
                    autoComplete="new-password"
                    spellCheck={false}
                    aria-describedby={row.error ? `setup-pw-error-${row.id}` : undefined}
                    onChange={(e) => setRow(row.id, { value: e.target.value, error: '' })}
                  />
                  {row.error && (
                    <div id={`setup-pw-error-${row.id}`} className="setup-field-error" role="alert">
                      {row.error}
                    </div>
                  )}
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={() => setRows((rs) => rs.filter((r) => r.id !== row.id))}
                  >
                    Remove
                  </button>
                </div>
              ))}
              <button type="button" className="btn btn-secondary" onClick={() => setRows((rs) => [...rs, newRow()])}>
                Add another password
              </button>
            </div>
          </>
        )}

        <button type="submit" className="btn btn-primary btn-block" disabled={busy}>
          {busy ? 'Saving…' : 'Save and continue'}
        </button>
        <button type="button" className="btn btn-secondary btn-block" onClick={skip} disabled={busy}>
          Skip
        </button>
      </form>
    </div>
  )
}
