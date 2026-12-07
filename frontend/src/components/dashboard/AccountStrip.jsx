import { Link } from 'react-router-dom'
import { formatMoney } from '../../utils/money.js'

export default function AccountStrip({ data }) {
  if (!data.accounts.length) return null
  return (
    <section aria-label="Accounts">
      <div className="dash__head">
        <h2 className="dash__title">Accounts</h2>
        <span className="dash__aside">Total {formatMoney(data.total_in_default, data.currency)}</span>
      </div>
      <div className="account-strip">
        {data.accounts.map((a) => (
          <Link key={a.id} to={`/accounts/${a.id}`} className="account-chip glass">
            <span className="account-chip__name">{a.name}</span>
            <span className="account-chip__balance">{formatMoney(a.balance, a.currency)}</span>
            {a.currency !== data.currency && (
              <span className="account-chip__sub">
                {a.balance_in_default == null ? 'no rate' : `≈ ${formatMoney(a.balance_in_default, data.currency)}`}
              </span>
            )}
          </Link>
        ))}
      </div>
    </section>
  )
}
