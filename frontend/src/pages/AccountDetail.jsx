import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { deleteAccount, getAccount } from '../api/accounts.js'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import AccountForm from '../components/accounts/AccountForm.jsx'
import CashPanel from '../components/accounts/CashPanel.jsx'
import DepositPanel from '../components/accounts/DepositPanel.jsx'
import SendersPanel from '../components/accounts/SendersPanel.jsx'
import SetBalance from '../components/accounts/SetBalance.jsx'
import { WAITING_TEXT, accountTypeMeta, fundingWait } from '../components/accounts/accountTypes.js'
import { formatDate } from '../utils/format.js'
import { formatDefaultEquivalent, formatMoney } from '../utils/money.js'
import { shownIcon } from '../components/ui/emojiData.js'
import '../components/accounts/Accounts.css'

export default function AccountDetail() {
  const { id } = useParams()
  const navigate = useNavigate()
  const { user } = useAuth()
  const [account, setAccount] = useState(null)
  const [error, setError] = useState('')
  const [showForm, setShowForm] = useState(false)
  const [confirmingDelete, setConfirmingDelete] = useState(false)

  async function load() {
    setError('')
    try {
      setAccount(await getAccount(id))
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load account.')
    }
  }

  useEffect(() => {
    load()
  }, [id])

  async function handleDelete() {
    setError('')
    try {
      await deleteAccount(id)
      navigate('/accounts')
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not delete account.')
    }
  }

  if (error) {
    return (
      <div className="page-container page-container--narrow">
        <Link to="/accounts" className="back-link">
          ← Back to accounts
        </Link>
        <div className="form-error">{error}</div>
      </div>
    )
  }

  if (!account) {
    return (
      <div className="page-container page-container--narrow">
        <Skeleton count={3} height={72} />
      </div>
    )
  }

  const meta = accountTypeMeta(account.type)
  const waiting = fundingWait(account)

  return (
    <div className="page-container page-container--narrow">
      <Link to="/accounts" className="back-link">
        ← Back to accounts
      </Link>

      <div className={`account-hero glass account-hero--${account.type}`}>
        <div className="account-hero__top">
          <div className="account-hero__icon" aria-hidden="true">
            {shownIcon(account.icon) || meta.glyph}
          </div>
          <div className="amount account-hero__balance">
            {formatMoney(waiting ?? account.balance, account.currency)}
            <span className="account-card__secondary">
              {waiting ? WAITING_TEXT : formatDefaultEquivalent(account.balance_in_default, account.currency, user?.default_currency)}
            </span>
          </div>
        </div>
        <h1 className="account-hero__name">{account.name}</h1>
        <div className="account-hero__meta">
          {meta.label}
          {account.bank_name ? ` · ${account.bank_name}` : ''}
          {account.client_id ? ` · Client ID ${account.client_id}` : ''}
          {account.last_four_digits ? ` · ••••${account.last_four_digits}` : ''}
          {account.last_four_digits && account.other_last_fours?.length
            ? ` · also ${account.other_last_fours.map((n) => `••••${n}`).join(', ')}`
            : ''}
        </div>
      </div>

      <DepositPanel account={account} onChanged={load} />
      <CashPanel account={account} onChanged={load} />

      <div className="account-actions">
        <button type="button" className="btn btn-secondary" onClick={() => setShowForm(true)}>
          Edit
        </button>
        <SetBalance account={account} onChanged={load} />
        {confirmingDelete ? (
          <button type="button" className="btn btn-danger" onClick={handleDelete}>
            Confirm delete?
          </button>
        ) : (
          <button type="button" className="btn btn-secondary" onClick={() => setConfirmingDelete(true)}>
            Delete
          </button>
        )}
      </div>

      <SendersPanel account={account} onChanged={load} />

      <h2 className="section-title">Recent transactions</h2>

      {account.recent_transactions.length === 0 && <p className="muted">No transactions yet.</p>}

      {account.recent_transactions.length > 0 && (
        <div className="recent-list glass">
          {account.recent_transactions.map((tx) => {
            const isInflow = tx.destination_account_id === account.id
            return (
              <Link key={tx.id} to={`/transactions/${tx.id}`} className="recent-row">
                <span className="recent-row__date">{formatDate(tx.date)}</span>
                <span className="recent-row__desc">{tx.title || tx.description}</span>
                <span className={`amount recent-row__amount ${isInflow ? 'recent-row__amount--in' : 'recent-row__amount--out'}`}>
                  {isInflow ? '+' : '−'}
                  {formatMoney(tx.total_amount, tx.currency)}
                </span>
              </Link>
            )
          })}
        </div>
      )}

      {showForm && (
        <AccountForm
          account={account}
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
