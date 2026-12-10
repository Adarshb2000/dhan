import { useState } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import { changeCredentials } from '../api/auth.js'
import { useAuth } from '../context/AuthContext.jsx'
import './Auth.css'

// Shown instead of the app while the account has a temporary password. No navigation.
export default function ChangeCredentials() {
  const { user, applySession, logout } = useAuth()
  const navigate = useNavigate()
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [confirm, setConfirm] = useState('')
  const [newUsername, setNewUsername] = useState('')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  if (user && !user.must_change_password) return <Navigate to="/" replace />

  // The first-start admin account must pick a different username as well.
  const needsUsername = user?.username === 'admin'

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    if (next !== confirm) {
      setError('New passwords do not match.')
      return
    }
    setSubmitting(true)
    try {
      const data = await changeCredentials({
        currentPassword: current,
        newPassword: next,
        newUsername: needsUsername ? newUsername : undefined,
      })
      applySession(data, next)
      navigate('/', { replace: true })
    } catch (err) {
      const detail = err.response?.data?.detail
      setError(typeof detail === 'string' ? detail : 'Could not change credentials. Check the values and try again.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="auth-page">
      <form className="auth-card glass animate-slide-up" onSubmit={handleSubmit}>
        <div className="auth-logo accent-gradient-bg">₹</div>
        <h1 className="auth-title">
          Secure your <span className="accent-text">Paisa</span> account
        </h1>
        <p className="auth-subtitle">
          {needsUsername
            ? 'This account uses a temporary username and password. Choose your own to continue.'
            : 'This account uses a temporary password. Choose your own to continue.'}
        </p>

        {error && <div className="auth-error">{error}</div>}

        {needsUsername && (
          <>
            <label htmlFor="new-username">New username (not &quot;admin&quot;)</label>
            <input
              id="new-username"
              value={newUsername}
              onChange={(e) => setNewUsername(e.target.value)}
              required
              minLength={3}
              maxLength={32}
              pattern="[A-Za-z0-9][A-Za-z0-9._\-]{2,31}"
              autoComplete="username"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
            />
          </>
        )}

        <label htmlFor="cur-pw">Current (temporary) password</label>
        <input id="cur-pw" type="password" value={current} onChange={(e) => setCurrent(e.target.value)} required autoComplete="current-password" />

        <label htmlFor="new-pw">New password (min 8 characters)</label>
        <input id="new-pw" type="password" value={next} onChange={(e) => setNext(e.target.value)} required minLength={8} maxLength={128} autoComplete="new-password" />

        <label htmlFor="conf-pw">Confirm new password</label>
        <input id="conf-pw" type="password" value={confirm} onChange={(e) => setConfirm(e.target.value)} required minLength={8} autoComplete="new-password" />

        <button type="submit" className="btn btn-primary btn-block" disabled={submitting}>
          {submitting ? 'Saving…' : 'Save and continue'}
        </button>
        <button
          type="button"
          className="btn btn-secondary btn-block"
          onClick={() => {
            logout()
            navigate('/login')
          }}
        >
          Log out
        </button>
      </form>
    </div>
  )
}
