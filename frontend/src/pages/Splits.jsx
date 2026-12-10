import { useCallback, useEffect, useState } from 'react'
import { getSplitSummary } from '../api/splits.js'
import { listAccounts } from '../api/accounts.js'
import { useToast } from '../context/ToastContext.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import PersonSummary from '../components/splits/PersonSummary.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import { formatMoney } from '../utils/money.js'
import '../components/splits/Splits.css'

export default function Splits() {
  const { user } = useAuth()
  const toast = useToast()
  const defaultCurrency = user?.default_currency || 'INR'
  const [summary, setSummary] = useState(null)
  const [accounts, setAccounts] = useState([])
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    try {
      const [data, accs] = await Promise.all([getSplitSummary(), listAccounts()])
      setSummary(data)
      setAccounts(accs)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load splits.')
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  return (
    <div className="page-container page-container--narrow splits-page">
      <h1 className="page-title">Splits</h1>

      <PullToRefresh onRefresh={load}>
        {error && <div className="form-error">{error}</div>}

        {!summary && !error && <Skeleton count={3} height={64} />}

        {summary && summary.people.length === 0 && (
          <EmptyState
            title="Nobody owes anything"
            hint="Split a transaction from its detail page to track who owes whom."
          />
        )}

        {summary && summary.people.length > 0 && (
          <>
            <div className="splits-totals glass">
              <div>
                <span className="splits-totals__label">Owed to you</span>
                <span className="amount splits-totals__value">
                  {formatMoney(summary.total_owed_to_me, defaultCurrency)}
                </span>
              </div>
              <div>
                <span className="splits-totals__label">You owe</span>
                <span className="amount splits-totals__value">{formatMoney(summary.total_i_owe, defaultCurrency)}</span>
              </div>
              <div>
                <span className="splits-totals__label">Net</span>
                <span className="amount splits-totals__value">{formatMoney(summary.net, defaultCurrency)}</span>
              </div>
            </div>
            <div className="person-list">
              {summary.people.map((person) => (
                <PersonSummary
                  key={person.person_name}
                  person={person}
                  defaultCurrency={defaultCurrency}
                  accounts={accounts}
                  onChanged={async () => {
                    await load()
                    toast.success('Split settled')
                  }}
                />
              ))}
            </div>
          </>
        )}
      </PullToRefresh>
    </div>
  )
}
