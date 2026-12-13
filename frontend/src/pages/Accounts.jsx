import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { deleteAccount, listAccounts } from '../api/accounts.js'
import AccountCard from '../components/accounts/AccountCard.jsx'
import AccountForm from '../components/accounts/AccountForm.jsx'
import SwipeActions from '../components/ui/SwipeActions.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import { useToast } from '../context/ToastContext.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { fundingWait, groupAccounts } from '../components/accounts/accountTypes.js'
import { formatMoney } from '../utils/money.js'
import '../components/accounts/Accounts.css'

export default function Accounts() {
  const { user } = useAuth()
  const defaultCurrency = user?.default_currency || 'INR'
  const [accounts, setAccounts] = useState(null)
  const [error, setError] = useState('')
  // Processing links here with ?last_four=NNNN to add the account a message was meant for.
  const [searchParams, setSearchParams] = useSearchParams()
  const prefill = /^\d{4}$/.test(searchParams.get('last_four') || '') ? searchParams.get('last_four') : ''
  const [showForm, setShowForm] = useState(Boolean(prefill))
  const [editing, setEditing] = useState(null)

  const toast = useToast()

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

  async function handleDelete(account) {
    if (!window.confirm(`Delete account "${account.name}"?`)) return
    setError('')
    try {
      await deleteAccount(account.id)
      await load()
      toast.success('Account deleted')
    } catch (err) {
      toast.fromError(err, 'Could not delete account.')
    }
  }

  // Sum of default-currency equivalents (server-resolved), not native amounts.
  // Accounts whose rate is unavailable (null) are excluded from the total.
  const rated = (accounts || []).filter((account) => account.balance_in_default != null)
  const unrated = (accounts || []).length - rated.length
  const sumCents = (list) =>
    list.reduce((sum, account) => sum + (account.balance_in_default == null ? 0 : Math.round(Number(account.balance_in_default) * 100)), 0)
  const totalCents = sumCents(rated)
  // A section shows what its cards show: a deposit whose funding debit waits in Review counts at its principal
  // (default currency only). Net does not: the bank's balance still holds that money until the debit is approved.
  const waitingCents = (list) =>
    list.reduce((sum, account) => {
      const principal = fundingWait(account)
      return principal && account.currency === defaultCurrency ? sum + Math.round(Number(principal) * 100) : sum
    }, 0)
  const sections = groupAccounts(accounts || [])

  return (
    <div className="page-container accounts-page">
      <div className="page-header accounts-header">
        <h1 className="page-title">Accounts</h1>
        <button type="button" className="btn btn-secondary btn-sm" onClick={() => setShowForm(true)}>
          Add account
        </button>
      </div>
      <div className="accounts-summary">
        {accounts && (
          <span className="amount accounts-header__total">
            Net {formatMoney(totalCents / 100, defaultCurrency)}
            {unrated > 0 && (
              <small className="accounts-header__note">
                {' '}
                (excl. {unrated} account{unrated === 1 ? '' : 's'} without a rate)
              </small>
            )}
          </span>
        )}
      </div>

      {error && <div className="form-error">{error}</div>}

      <PullToRefresh onRefresh={load}>
        {!accounts && !error && <Skeleton count={4} height={76} />}

        {accounts && accounts.length === 0 && (
          <EmptyState
            title="No accounts yet"
            hint="Add a bank account, card, wallet or cash to start tracking."
            actionLabel="Add account"
            onAction={() => setShowForm(true)}
          />
        )}

        {accounts && accounts.length > 0 && (
          sections.map((section) => {
            const missing = section.accounts.filter((a) => a.balance_in_default == null).length
            const waiting = waitingCents(section.accounts)
            return (
              <section key={section.id} className="accounts-section" aria-labelledby={`accounts-section-${section.id}`}>
                <h2 id={`accounts-section-${section.id}`} className="accounts-section__head">
                  <span>
                    {section.label} <span className="accounts-section__count">{section.accounts.length}</span>
                  </span>
                  <span className="amount accounts-section__total">
                    {formatMoney((sumCents(section.accounts) + waiting) / 100, defaultCurrency)}
                    {waiting > 0 && <small className="accounts-header__note"> (incl. {formatMoney(waiting / 100, defaultCurrency)} waiting in Review)</small>}
                    {missing > 0 && <small className="accounts-header__note"> (excl. {missing} without a rate)</small>}
                  </span>
                </h2>
                <div className="accounts-grid">
                  {section.accounts.map((account) => {
                    const system = account.type === 'splits'
                    return (
                      <SwipeActions
                        key={account.id}
                        layout="card"
                        onEdit={system ? undefined : () => setEditing(account)}
                        onDelete={system ? undefined : () => handleDelete(account)}
                      >
                        <AccountCard account={account} defaultCurrency={defaultCurrency} />
                      </SwipeActions>
                    )
                  })}
                </div>
              </section>
            )
          })
        )}
      </PullToRefresh>

      {(showForm || editing) && (
        <AccountForm
          account={editing || undefined}
          initialLastFour={editing ? '' : prefill}
          onClose={() => {
            setShowForm(false)
            setEditing(null)
            if (prefill) setSearchParams({}, { replace: true })
          }}
          onSaved={() => {
            toast.success(editing ? 'Account saved' : 'Account added')
            setShowForm(false)
            setEditing(null)
            if (prefill) setSearchParams({}, { replace: true })
            load()
          }}
        />
      )}
    </div>
  )
}
