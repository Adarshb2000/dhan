import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { changeCredentials, countTransactions, updateProfile } from '../api/auth.js'
import DocumentPasswords from '../components/settings/DocumentPasswords.jsx'
import ResetDataModal from '../components/settings/ResetDataModal.jsx'
import CurrencyPicker from '../components/ui/CurrencyPicker.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import { usePwa } from '../context/PwaContext.jsx'
import { useTheme } from '../context/ThemeContext.jsx'
import { useToast } from '../context/ToastContext.jsx'
import '../components/settings/Settings.css'

function Section({ title, children }) {
  return (
    <section className="settings-card glass animate-fade-in">
      <h2 className="settings-card__title">{title}</h2>
      {children}
    </section>
  )
}

export default function Settings() {
  const { user, updateUser, applySession, logout } = useAuth()
  const { theme, toggle } = useTheme()
  const { canInstall, promptInstall, showIosHint, dismissIosHint } = usePwa()
  const toast = useToast()
  const navigate = useNavigate()
  const { refresh: refreshReviewCount } = useReviewCount()
  const [showReset, setShowReset] = useState(false)

  const [name, setName] = useState(user?.name || '')
  const [dob, setDob] = useState(user?.date_of_birth || '')
  const [savingProfile, setSavingProfile] = useState(false)

  const [currency, setCurrency] = useState(user?.default_currency || 'INR')
  const [txCount, setTxCount] = useState(null)
  const [savingCurrency, setSavingCurrency] = useState(false)

  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [confirm, setConfirm] = useState('')
  const [savingPw, setSavingPw] = useState(false)

  useEffect(() => {
    countTransactions().then(setTxCount).catch(() => setTxCount(null))
  }, [])

  const currencyLocked = txCount === null || txCount > 0
  const today = new Date().toISOString().slice(0, 10)

  async function saveProfile(e) {
    e.preventDefault()
    setSavingProfile(true)
    try {
      const updated = await updateProfile({ name, date_of_birth: dob || null })
      updateUser(updated)
      toast.success('Profile saved')
    } catch (err) {
      toast.fromError(err, 'Could not save profile.')
    } finally {
      setSavingProfile(false)
    }
  }

  async function saveCurrency(e) {
    e.preventDefault()
    setSavingCurrency(true)
    try {
      const updated = await updateProfile({ default_currency: currency })
      updateUser(updated)
      toast.success('Default currency updated')
    } catch (err) {
      toast.fromError(err, 'Could not change currency.')
    } finally {
      setSavingCurrency(false)
    }
  }

  async function savePassword(e) {
    e.preventDefault()
    if (next !== confirm) {
      toast.error('New passwords do not match.')
      return
    }
    setSavingPw(true)
    try {
      // The server revokes every other session and returns a fresh token for this one.
      applySession(await changeCredentials({ currentPassword: current, newPassword: next }), next)
      setCurrent('')
      setNext('')
      setConfirm('')
      toast.success('Password changed')
    } catch (err) {
      const detail = err.response?.data?.detail
      toast.error(typeof detail === 'string' ? detail : 'Could not change password.')
    } finally {
      setSavingPw(false)
    }
  }

  function handleLogout() {
    logout()
    navigate('/login')
  }

  return (
    <div className="page-container settings-page">
      <h1 className="section-title">Settings</h1>

      <Section title="Profile">
        <form onSubmit={saveProfile} className="settings-form">
          <p className="settings-email">@{user?.username}</p>
          <div className="form-field">
            <label htmlFor="set-name">Name</label>
            <input id="set-name" value={name} maxLength={100} required onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="form-field">
            <label htmlFor="set-dob">Date of birth</label>
            <input id="set-dob" type="date" value={dob} max={today} onChange={(e) => setDob(e.target.value)} />
            <p className="settings-hint">Used to unlock password-protected statements you upload.</p>
          </div>
          <button type="submit" className="btn btn-primary" disabled={savingProfile || !name.trim()}>
            {savingProfile ? 'Saving…' : 'Save profile'}
          </button>
        </form>
      </Section>

      <Section title="Default currency">
        <form onSubmit={saveCurrency} className="settings-form">
          <div className="form-field">
            <label htmlFor="set-currency">Currency</label>
            <CurrencyPicker id="set-currency" value={currency} onChange={setCurrency} readOnly={currencyLocked} />
          </div>
          <p className="settings-hint" id="currency-note">
            {txCount === null
              ? 'Checking whether you have transactions…'
              : txCount > 0
                ? 'Locked: you already have transactions. Every stored exchange rate and split balance is relative to this currency, so changing it would corrupt your history.'
                : 'You can change this until you record your first transaction. After that it is locked. Warning: budget amounts you already set are not converted and will be read in the new currency.'}
          </p>
          <button
            type="submit"
            className="btn btn-primary"
            disabled={currencyLocked || savingCurrency || currency === user?.default_currency}
          >
            {savingCurrency ? 'Saving…' : 'Change currency'}
          </button>
        </form>
      </Section>

      <Section title="Change password">
        <form onSubmit={savePassword} className="settings-form">
          <div className="form-field">
            <label htmlFor="set-cur-pw">Current password</label>
            <input id="set-cur-pw" type="password" autoComplete="current-password" value={current} required onChange={(e) => setCurrent(e.target.value)} />
          </div>
          <div className="form-field">
            <label htmlFor="set-new-pw">New password</label>
            <input id="set-new-pw" type="password" autoComplete="new-password" minLength={8} maxLength={128} value={next} required onChange={(e) => setNext(e.target.value)} />
          </div>
          <div className="form-field">
            <label htmlFor="set-conf-pw">Confirm new password</label>
            <input id="set-conf-pw" type="password" autoComplete="new-password" minLength={8} value={confirm} required onChange={(e) => setConfirm(e.target.value)} />
          </div>
          <button type="submit" className="btn btn-primary" disabled={savingPw || !current || next.length < 8}>
            {savingPw ? 'Saving…' : 'Change password'}
          </button>
        </form>
      </Section>

      <Section title="Document passwords">
        <DocumentPasswords />
      </Section>

      <Section title="Appearance">
        <div className="settings-row">
          <span>{theme === 'dark' ? 'Dark theme' : 'Light theme'}</span>
          <button type="button" className="btn btn-ghost" onClick={toggle} aria-label="Toggle theme">
            Switch to {theme === 'dark' ? 'light' : 'dark'}
          </button>
        </div>
      </Section>

      <Section title="App">
        {canInstall ? (
          <div className="settings-row">
            <span>Install Paisa on this device</span>
            <button type="button" className="btn btn-primary" onClick={promptInstall}>
              Install app
            </button>
          </div>
        ) : showIosHint ? (
          <div className="settings-row">
            <span>On iPhone or iPad: tap Share, then &quot;Add to Home Screen&quot;.</span>
            <button type="button" className="btn btn-ghost" onClick={dismissIosHint}>
              Got it
            </button>
          </div>
        ) : (
          <p className="settings-hint">Install is available from your browser menu when supported.</p>
        )}
        <div className="settings-row">
          <span>Export my data</span>
          <button type="button" className="btn btn-ghost" disabled title="Coming soon">
            Coming soon
          </button>
        </div>
      </Section>

      <section className="settings-card settings-danger glass animate-fade-in">
        <h2 className="settings-card__title">Danger zone</h2>
        <p className="settings-hint">
          Reset data clears your transactions, receipts, imports, holdings and budgets and starts you over. Your login,
          accounts, categories and tags stay.
        </p>
        <button type="button" className="btn btn-danger btn-block" onClick={() => setShowReset(true)}>
          Reset data
        </button>
      </section>

      <button type="button" className="btn btn-ghost btn-block" onClick={handleLogout}>
        Log out
      </button>

      {showReset && (
        <ResetDataModal
          onClose={() => setShowReset(false)}
          onDone={() => {
            setShowReset(false)
            refreshReviewCount()
            toast.success('Your data was cleared. You are starting fresh.')
            navigate('/')
          }}
        />
      )}
    </div>
  )
}
