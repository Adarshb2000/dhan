import { Link } from 'react-router-dom'
import { formatMoney } from '../../utils/money.js'

export default function AccountStrip({ data }) {
  if (!data.accounts.length) return null
  return (
    <section aria-label="Accounts">
      <div className="section-head">
        <h2 className="section-head__title">Accounts</h2>
        <span className="section-head__aside">Total {formatMoney(data.total_in_default, data.currency)}</span>
      </div>
      <div className="account-strip">
        {data.accounts.map((a) => (
          <Link key={a.id} to={`/accounts/${a.id}`} className="account-chip card">
            <span className="account-chip__name">{a.name}</span>
            <span className="amount account-chip__balance">{formatMoney(a.balance, a.currency)}</span>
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
