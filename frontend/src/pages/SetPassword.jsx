import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { checkPasswordLink, usePasswordLink } from '../api/auth.js'
import { useAuth } from '../context/AuthContext.jsx'
import { deviceId } from '../utils/device.js'
import './Auth.css'

// The page an emailed set-password link opens. The token is in the URL fragment, so no server or proxy ever sees it:
// it is read once, kept in memory, and removed from the address bar.
// A fragment seen again after it was removed (React renders twice in development) still gives the same token.
let kept = ''
function readToken() {
  const found = window.location.hash.replace(/^#/, '')
  if (found) {
    kept = found
    window.history.replaceState(null, '', window.location.pathname + window.location.search)
  }
  return kept
}

function Expired() {
  return (
    <div className="auth-page">
      <div className="auth-card glass animate-slide-up">
        <div className="auth-logo accent-gradient-bg">₹</div>
        <h1 className="auth-title">This link has expired</h1>
        <p className="auth-subtitle">
          It was already used, or it is older than 24 hours. Ask your admin for a new link, or ask for a new password
          below.
        </p>
        <Link className="btn btn-primary btn-block" to="/login?forgot=1">
          Ask for a new password
        </Link>
      </div>
    </div>
  )
}

export default function SetPassword() {
  const { signInWithLink } = useAuth()
  const navigate = useNavigate()
  // Read once: a second read (React strict mode, a re-render) would find the fragment already removed.
  const tokenRef = useRef(null)
  if (tokenRef.current === null) tokenRef.current = readToken()
  const token = tokenRef.current
  // null: checking; false: expired; otherwise { purpose, username, name }
  const [info, setInfo] = useState(token ? null : false)
  const [next, setNext] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    if (!token) return
    let live = true
    checkPasswordLink(token)
      .then((data) => live && setInfo(data))
      .catch(() => live && setInfo(false))
    return () => {
      live = false
    }
  }, [token])

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    if (next !== confirm) {
      setError('The two passwords do not match.')
      return
    }
    setSubmitting(true)
    try {
      const data = await usePasswordLink(token, next, deviceId())
      signInWithLink(data, next)
      navigate('/', { replace: true })
    } catch (err) {
      if (err.response?.status === 410) {
        setInfo(false)
        return
      }
      const detail = err.response?.data?.detail
      setError(typeof detail === 'string' ? detail : 'Could not save the password. Check it and try again.')
    } finally {
      setSubmitting(false)
    }
  }

  if (info === false) return <Expired />
  if (info === null) {
    return (
      <div className="auth-page">
        <p className="settings-hint">Checking your link…</p>
      </div>
    )
  }

  const isReset = info.purpose === 'reset'
  return (
    <div className="auth-page">
      <form className="auth-card glass animate-slide-up" onSubmit={handleSubmit}>
        <div className="auth-logo accent-gradient-bg">₹</div>
        <h1 className="auth-title">
          Choose your <span className="accent-text">Paisa</span> password
        </h1>
        <p className="auth-subtitle">
          Hello {info.name}. Your username is <strong>{info.username}</strong>.
        </p>

        {isReset && (
          <p className="form-warning">
            <strong>A reset permanently locks every email already stored in your Inbox.</strong> Your accounts and
            transactions stay. Mail that arrives from now on is readable.
          </p>
        )}

        {error && <div className="auth-error">{error}</div>}

        <label htmlFor="sp-new">New password (min 8 characters)</label>
        <input id="sp-new" type="password" value={next} onChange={(e) => setNext(e.target.value)} required minLength={8} maxLength={128} autoComplete="new-password" />

        <label htmlFor="sp-confirm">Confirm new password</label>
        <input id="sp-confirm" type="password" value={confirm} onChange={(e) => setConfirm(e.target.value)} required minLength={8} maxLength={128} autoComplete="new-password" />

        <button type="submit" className="btn btn-primary btn-block" disabled={submitting}>
          {submitting ? 'Saving…' : 'Save and sign in'}
        </button>
      </form>
    </div>
  )
}
