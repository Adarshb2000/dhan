import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useAuth } from '../context/AuthContext.jsx'
import './Auth.css'

export default function Register() {
  const { register } = useAuth()
  const navigate = useNavigate()
  const [form, setForm] = useState({
    name: '',
    email: '',
    password: '',
    date_of_birth: '',
    default_currency: 'INR',
  })
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  function update(field) {
    return (e) => setForm((f) => ({ ...f, [field]: e.target.value }))
  }

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setSubmitting(true)
    try {
      await register({
        ...form,
        date_of_birth: form.date_of_birth || null,
      })
      navigate('/')
    } catch (err) {
      setError(err.response?.data?.detail || 'Registration failed. Please try again.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="auth-page">
      <form className="auth-card glass animate-slide-up" onSubmit={handleSubmit}>
        <div className="auth-logo accent-gradient-bg">₹</div>
        <h1 className="auth-title">
          Create your <span className="accent-text">Paisa</span> account
        </h1>
        <p className="auth-subtitle">Your finances, AI-tracked</p>

        {error && <div className="auth-error">{error}</div>}

        <label htmlFor="name">Name</label>
        <input id="name" value={form.name} onChange={update('name')} placeholder="Ada Lovelace" required autoComplete="name" />

        <label htmlFor="email">Email</label>
        <input id="email" type="email" value={form.email} onChange={update('email')} placeholder="you@example.com" required autoComplete="email" />

        <label htmlFor="password">Password (min 8 characters)</label>
        <input id="password" type="password" value={form.password} onChange={update('password')} placeholder="••••••••" required minLength={8} autoComplete="new-password" />

        <label htmlFor="dob">Date of birth</label>
        <input id="dob" type="date" value={form.date_of_birth} onChange={update('date_of_birth')} />

        <label htmlFor="currency">Default currency</label>
        <select id="currency" value={form.default_currency} onChange={update('default_currency')}>
          <option value="INR">INR — ₹</option>
          <option value="USD">USD — $</option>
          <option value="EUR">EUR — €</option>
          <option value="GBP">GBP — £</option>
        </select>

        <button type="submit" className="btn btn-primary btn-block" disabled={submitting}>
          {submitting ? 'Creating account…' : 'Create account'}
        </button>

        <p className="auth-switch">
          Already have an account? <Link to="/login">Sign in</Link>
        </p>
      </form>
    </div>
  )
}
