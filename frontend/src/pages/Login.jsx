import { useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useAuth } from '../context/AuthContext.jsx'
import PasswordRequestModal from '../components/public/PasswordRequestModal.jsx'
import './Auth.css'

export default function Login() {
  const { login, allowSignup } = useAuth()
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [params] = useSearchParams()
  // /login?forgot=1 (from an expired set-password link) opens the password request straight away.
  const [forgot, setForgot] = useState(params.get('forgot') === '1')

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setSubmitting(true)
    try {
      await login(username, password)
      navigate('/')
    } catch (err) {
      setError(err.response?.data?.detail || 'Login failed. Check your credentials.')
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

        <label htmlFor="username">Username</label>
        <input
          id="username"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          placeholder="your username"
          required
          autoComplete="username"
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
