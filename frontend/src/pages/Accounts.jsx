import { useEffect, useState } from 'react'
import { listAccounts } from '../api/accounts.js'
import AccountCard from '../components/accounts/AccountCard.jsx'
import AccountForm from '../components/accounts/AccountForm.jsx'
import { formatMoney } from '../utils/format.js'
import '../components/accounts/Accounts.css'

export default function Accounts() {
  const [accounts, setAccounts] = useState(null)
  const [error, setError] = useState('')
  const [showForm, setShowForm] = useState(false)

  async function load() {
    setError('')
    try {
      setAccounts(await listAccounts())
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load accounts.')
    }
  }

  useEffect(() => {
    load()
  }, [])

  const total = (accounts || []).reduce((sum, account) => sum + Number(account.balance), 0)

  return (
    <div className="page-container accounts-page">
      <div className="accounts-header">
        <h1 className="section-title">Accounts</h1>
        {accounts && (
          <span className="accounts-header__total">Net {formatMoney(total, 'INR')}</span>
        )}
      </div>

      {error && <div className="form-error">{error}</div>}

      {!accounts && !error && <p className="muted">Loading…</p>}

      {accounts && accounts.length === 0 && (
        <p className="muted">No accounts yet — create your first one.</p>
      )}

      {accounts && accounts.length > 0 && (
        <div className="accounts-grid">
          {accounts.map((account) => (
            <AccountCard key={account.id} account={account} />
          ))}
        </div>
      )}

      <button type="button" className="fab" onClick={() => setShowForm(true)} aria-label="Add account">
        +
      </button>

      {showForm && (
        <AccountForm
          onClose={() => setShowForm(false)}
          onSaved={() => {
            setShowForm(false)
            load()
          }}
        />
      )}
    </div>
  )
}
