import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useAuth } from '../context/AuthContext.jsx'
import { conditionalSupported, passkeysSupported } from '../crypto/passkeys.js'
import PasswordRequestModal from '../components/public/PasswordRequestModal.jsx'
import './Auth.css'

export default function Login() {
  const { login, loginWithPasskey, passkeysEnabled, allowSignup } = useAuth()
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [params] = useSearchParams()
  // /login?forgot=1 (from an expired set-password link) opens the password request straight away.
  const [forgot, setForgot] = useState(params.get('forgot') === '1')

  const canPasskey = passkeysEnabled && passkeysSupported()
  // The autofill ("conditional") request waits behind the username field; the button and a password sign-in cancel it.
  const conditional = useRef(null)
  const conditionalOk = useRef(false)

  function stopConditional() {
    conditional.current?.abort()
    conditional.current = null
  }

  function passkeyError(err) {
    if (err?.name === 'AbortError') return ''
    if (err?.name === 'NotAllowedError') return 'The passkey was not used. Try again, or sign in with your password.'
    if (err?.response?.status === 429) return 'Too many failed attempts. Try again later.'
    return err?.response?.data?.detail || 'Passkey sign-in failed. Use your password instead.'
  }

  // Starts (or restarts) the autofill request. A failed sign-in calls this again, because the browser used the
  // previous request up; an AbortError means we cancelled it on purpose, so nothing restarts.
  function startConditional() {
    stopConditional()
    const controller = new AbortController()
    conditional.current = controller
    loginWithPasskey({ signal: controller.signal, mediation: 'conditional' })
      .then(() => navigate('/'))
      .catch((err) => {
        if (controller.signal.aborted || err?.name === 'AbortError') return
        setError(passkeyError(err))
        if (conditional.current === controller) startConditional()
      })
  }

  useEffect(() => {
    if (!canPasskey) return undefined
    let cancelled = false
    conditionalSupported().then((ok) => {
      conditionalOk.current = ok
      if (ok && !cancelled) startConditional()
    })
    return () => {
      cancelled = true
      stopConditional()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canPasskey])

  async function handlePasskey() {
    setError('')
    stopConditional()
    setSubmitting(true)
    try {
      await loginWithPasskey()
      navigate('/')
    } catch (err) {
      setError(passkeyError(err))
      if (err?.name !== 'AbortError' && conditionalOk.current) startConditional()
    } finally {
      setSubmitting(false)
    }
  }

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    stopConditional()
    setSubmitting(true)
    try {
      await login(username, password)
      navigate('/')
    } catch (err) {
      setError(err.response?.data?.detail || 'Login failed. Check your credentials.')
      if (conditionalOk.current) startConditional()
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="auth-page">
      {forgot && <PasswordRequestModal onClose={() => setForgot(false)} />}
      <form className="auth-card glass animate-slide-up" onSubmit={handleSubmit}>
        <div className="auth-logo accent-gradient-bg">₹</div>
        <h1 className="auth-title">
          Welcome to <span className="accent-text">Paisa</span>
        </h1>
        <p className="auth-subtitle">Sign in to your expense tracker</p>

        {error && <div className="auth-error">{error}</div>}

        {canPasskey && (
          <>
            <button type="button" className="btn btn-secondary btn-block" onClick={handlePasskey} disabled={submitting}>
              Sign in with a passkey
            </button>
            <p className="auth-or">or use your password</p>
          </>
        )}

        <label htmlFor="username">Username</label>
        <input
          id="username"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          placeholder="your username"
          required
          autoComplete={canPasskey ? 'username webauthn' : 'username'}
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck={false}
        />

        <label htmlFor="password">Password</label>
        <input
          id="password"
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          placeholder="••••••••"
          required
          autoComplete="current-password"
        />

        <button type="submit" className="btn btn-primary btn-block" disabled={submitting}>
          {submitting ? 'Signing in…' : 'Sign in'}
        </button>

        <button type="button" className="link-btn" onClick={() => setForgot(true)}>
          Forgot password?
        </button>

        <p className="auth-switch">
          {allowSignup && (
            <>
              No account? <Link to="/register">Create one</Link>
              {' · '}
            </>
          )}
          <Link to="/welcome">What is Paisa?</Link>
        </p>
      </form>
    </div>
  )
}
