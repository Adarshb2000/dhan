import { Link } from 'react-router-dom'
import { formatMoney } from '../../utils/money.js'

// Colour band comes from the API's `status` (ok / warning / over); no limit
// math here.
export default function BudgetBars({ budgets, currency }) {
  if (!budgets.length) return null
  return (
    <section aria-label="Budget progress">
      <div className="section-head">
        <h2 className="section-head__title">Budgets</h2>
        <Link to="/budgets" className="section-head__aside">
          Manage
        </Link>
      </div>
      <ul className="budget-bars card">
        {budgets.map((b) => {
          const pct = Math.min(100, Math.max(0, b.percent_used || 0))
          return (
            <li key={b.id} className="budget-bar">
              <div className="budget-bar__top">
                <span className="budget-bar__name">{b.name}</span>
                <span className={`amount budget-bar__pct budget-bar__pct--${b.status}`}>{Math.round(b.percent_used)}%</span>
              </div>
              <div
                className="progress budget-bar__track"
                role="progressbar"
                aria-label={`${b.name} budget`}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(pct)}
              >
                <div className={`progress__fill budget-bar__fill budget-bar__fill--${b.status}`} style={{ width: `${pct}%` }} />
              </div>
              <span className="budget-bar__sub">
                {formatMoney(b.spent, currency)} of {formatMoney(b.amount, currency)} · {b.period_label}
              </span>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
