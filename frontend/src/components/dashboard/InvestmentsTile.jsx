import { Link } from 'react-router-dom'
import { formatMoney } from '../../utils/money.js'

export default function InvestmentsTile({ portfolio }) {
  const { totals, currency } = portfolio
  const gain = Number(totals.gain)
  const tone = gain > 0 ? 'positive' : gain < 0 ? 'negative' : ''
  return (
    <section aria-label="Investments">
      <div className="dash__head">
        <h2 className="dash__title">Investments</h2>
        <Link to="/portfolio" className="dash__aside">
          Portfolio
        </Link>
      </div>
      <Link to="/portfolio" className="invest-tile glass">
        <span className="invest-tile__value">{formatMoney(totals.value, currency)}</span>
        <span className={`invest-tile__gain ${tone}`}>
          {gain > 0 ? '+' : ''}
          {formatMoney(totals.gain, currency)}
          {totals.gain_pct != null && ` (${Number(totals.gain_pct) > 0 ? '+' : ''}${totals.gain_pct}%)`}
        </span>
      </Link>
    </section>
  )
}
