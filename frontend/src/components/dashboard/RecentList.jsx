import { Link } from 'react-router-dom'
import { formatDate } from '../../utils/format.js'
import { formatDefaultEquivalent, formatMoney } from '../../utils/money.js'

export default function RecentList({ items, defaultCurrency }) {
  return (
    <section aria-label="Recent transactions">
      <div className="section-head">
        <h2 className="section-head__title">Recent</h2>
        <Link to="/transactions" className="section-head__aside">
          See all
        </Link>
      </div>
      {items.length === 0 ? (
        <p className="muted">No transactions yet.</p>
      ) : (
        <ul className="recent card card--flush">
          {items.map((tx) => {
            const sign = tx.type === 'income' ? 'in' : tx.type === 'expense' ? 'out' : 'flat'
            return (
              <li key={tx.id}>
                <Link to={`/transactions/${tx.id}`} className="recent__row">
                  <span className="recent__main">
                    <span className="recent__desc">{tx.title || tx.description}</span>
                    <span className="recent__meta">
                      {formatDate(tx.date)}
                      {tx.category_name ? ` · ${tx.category_name}` : ''}
                    </span>
                  </span>
                  <span className="recent__amount-col">
                    <span className={`amount recent__amount recent__amount--${sign}`}>
                      {sign === 'in' ? '+' : sign === 'out' ? '−' : ''}
                      {formatMoney(tx.total_amount, tx.currency)}
                    </span>
                    <span className="recent__sub">{formatDefaultEquivalent(tx.amount_in_default, tx.currency, defaultCurrency)}</span>
                  </span>
                </Link>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
