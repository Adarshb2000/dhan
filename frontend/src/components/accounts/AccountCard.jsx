import { Link } from 'react-router-dom'
import { accountTypeMeta } from './accountTypes.js'
import { formatDefaultEquivalent, formatMoney } from '../../utils/money.js'

export default function AccountCard({ account, defaultCurrency }) {
  const meta = accountTypeMeta(account.type)
  return (
    <Link to={`/accounts/${account.id}`} className={`account-card glass account-card--${account.type}`}>
      <div className="account-card__icon" aria-hidden="true">
        {meta.glyph}
      </div>
      <div className="account-card__info">
        <div className="account-card__name">{account.name}</div>
        <div className="account-card__meta">
          {meta.label}
          {account.last_four_digits ? ` · ••••${account.last_four_digits}` : ''}
        </div>
      </div>
      <div className="account-card__balance">
        {account.type === 'brokerage' ? (
          <span className="account-card__split">
            Cash {formatMoney(account.balance, account.currency)} · Holdings{' '}
            {formatMoney(account.holdings_value ?? 0, 'INR')}
          </span>
        ) : (
          formatMoney(account.balance, account.currency)
        )}
        <span className="account-card__secondary">
          {formatDefaultEquivalent(account.balance_in_default, account.currency, defaultCurrency)}
        </span>
      </div>
    </Link>
  )
}
