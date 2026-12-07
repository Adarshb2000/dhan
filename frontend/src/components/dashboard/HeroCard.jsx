import AnimatedNumber from './AnimatedNumber.jsx'
import { formatMoney } from '../../utils/money.js'

const PERIODS = [
  { id: 'weekly', label: 'Week', phrase: 'this week', prev: 'last week' },
  { id: 'monthly', label: 'Month', phrase: 'this month', prev: 'last month' },
  { id: 'yearly', label: 'Year', phrase: 'this year', prev: 'last year' },
]

function Change({ pct, prev }) {
  if (pct == null) return <span className="hero__change hero__change--none">No spending {prev} to compare</span>
  const value = Number(pct)
  // For spending, up is bad (red) and down is good (green).
  const tone = value > 0 ? 'up' : value < 0 ? 'down' : 'flat'
  const arrow = value > 0 ? '▲' : value < 0 ? '▼' : '■'
  return (
    <span className={`hero__change hero__change--${tone}`}>
      {arrow} {Math.abs(value).toFixed(1)}% vs {prev}
    </span>
  )
}

export default function HeroCard({ summary, period, onPeriod }) {
  const meta = PERIODS.find((p) => p.id === period) || PERIODS[1]
  const currency = summary?.currency

  return (
    <section className="hero glass-strong" aria-label="Spending summary">
      <div className="hero__tabs" role="tablist" aria-label="Period">
        {PERIODS.map((p) => (
          <button
            key={p.id}
            type="button"
            role="tab"
            aria-selected={p.id === period}
            className={`hero__tab${p.id === period ? ' hero__tab--active' : ''}`}
            onClick={() => onPeriod(p.id)}
          >
            {p.label}
          </button>
        ))}
      </div>
      <p className="hero__label">Spent {meta.phrase}</p>
      <p className="hero__value accent-text">
        <AnimatedNumber value={summary.current.spent} currency={currency} />
      </p>
      <Change pct={summary.change.spent} prev={meta.prev} />
      <dl className="hero__row">
        <div>
          <dt>Income</dt>
          <dd>{formatMoney(summary.current.income, currency)}</dd>
        </div>
        <div>
          <dt>Net</dt>
          <dd className={Number(summary.current.net) < 0 ? 'hero__neg' : ''}>
            {formatMoney(summary.current.net, currency)}
          </dd>
        </div>
      </dl>
    </section>
  )
}
