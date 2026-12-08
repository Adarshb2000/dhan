import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { UnsupportedBrowser, WrongKeyPassword } from '../../crypto/mailCrypto.js'
import { useMailKey } from '../../crypto/useMailKey.js'
import { useAuth } from '../../context/AuthContext.jsx'
import './Inbox.css'

// Renders children(mailKey) once the mail key is available; otherwise the matching prompt.
export default function MailKeyGate({ children }) {
  const { state, mailKey, unlock } = useMailKey()
  const { logout } = useAuth()
  const navigate = useNavigate()
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  if (state === 'ready') return children(mailKey)

  if (state === 'loading') return <p className="inbox-note">Loading your inbox...</p>

  if (state === 'error') return <p className="inbox-note inbox-note--error">Could not load your inbox. Try again later.</p>

  if (state === 'unsupported') {
    return <p className="inbox-note inbox-note--error">This browser cannot open sealed mail. Open paisa over HTTPS (or on localhost) in a recent browser.</p>
  }

  if (state === 'disabled') {
    return (
      <div className="glass inbox-card">
        <h2 className="inbox-card__title">Mail is not set up on this server</h2>
        <p>The server admin has not turned on mail receiving. See how to connect email once they do.</p>
        <Link to="/inbox/connect" className="btn btn-ghost">
          Connect email
        </Link>
      </div>
    )
  }

  if (state === 'relogin') {
    return (
      <div className="glass inbox-card">
        <h2 className="inbox-card__title">One more step</h2>
        <p>Log out and log in again to finish setting up your inbox.</p>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => {
            logout()
            navigate('/login')
          }}
        >
          Log out
        </button>
      </div>
    )
  }

  async function handleUnlock(e) {
    e.preventDefault()
    setError('')
    setBusy(true)
    try {
      await unlock(password)
      setPassword('')
    } catch (err) {
      if (err instanceof WrongKeyPassword) setError('That password does not open your inbox.')
      else if (err instanceof UnsupportedBrowser) setError('This browser cannot open sealed mail. Open paisa over HTTPS (or on localhost) in a recent browser.')
      else setError('Could not unlock your inbox.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="glass inbox-card" onSubmit={handleUnlock}>
      <h2 className="inbox-card__title">Unlock your inbox</h2>
      <p>
        Your mail is sealed with a key that is opened by your password. This browser does not have it yet. Enter your
        password once to unlock it. It is not stored.
      </p>
      {error && <div className="inbox-error">{error}</div>}
      <label htmlFor="inbox-unlock">Password</label>
      <input
        id="inbox-unlock"
        type="password"
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        autoComplete="current-password"
        required
      />
      <button type="submit" className="btn btn-primary" disabled={busy || !password}>
        {busy ? 'Unlocking...' : 'Unlock'}
      </button>
    </form>
  )
}
