import SegmentedControl from '../ui/SegmentedControl.jsx'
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
    <section className="hero card" aria-label="Spending summary">
      <SegmentedControl
        kind="tab"
        label="Period"
        className="hero__tabs"
        options={PERIODS.map((p) => ({ value: p.id, label: p.label }))}
        value={period}
        onChange={onPeriod}
      />
      <p className="hero__label">Spent {meta.phrase}</p>
      <p className="amount hero__value">
        <AnimatedNumber value={summary.current.spent} currency={currency} />
      </p>
      <Change pct={summary.change.spent} prev={meta.prev} />
      <dl className="hero__row">
        <div>
          <dt>Income</dt>
          <dd className="amount">{formatMoney(summary.current.income, currency)}</dd>
        </div>
        <div>
          <dt>Net</dt>
          <dd className={`amount${Number(summary.current.net) < 0 ? ' hero__neg' : ''}`}>
            {formatMoney(summary.current.net, currency)}
          </dd>
        </div>
      </dl>
    </section>
  )
}
