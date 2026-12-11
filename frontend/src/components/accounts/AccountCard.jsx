import { Link } from 'react-router-dom'
import { accountTypeMeta, maturesText } from './accountTypes.js'
import { formatDate } from '../../utils/format.js'
import { formatDefaultEquivalent, formatMoney } from '../../utils/money.js'

export default function AccountCard({ account, defaultCurrency }) {
  const meta = accountTypeMeta(account.type)
  const deposit = account.deposit
  const matures = maturesText(deposit)
  return (
    <Link to={`/accounts/${account.id}`} className={`account-card glass account-card--${account.type}`}>
      <div className="account-card__icon" aria-hidden="true">
        {meta.glyph}
      </div>
      <div className="account-card__info">
        <div className="account-card__name" title={account.name}>{account.name}</div>
        <div className="account-card__meta">
          {meta.label}
          {account.client_id ? ` · ${account.client_id}` : ''}
          {account.last_four_digits ? ` · ••••${account.last_four_digits}` : ''}
          {deposit?.rate ? ` · ${Number(deposit.rate)}%` : ''}
        </div>
        {matures && (
          <div className="account-card__matures">
            {matures}
            {deposit?.status === 'open' && deposit.maturity_date ? ` (${formatDate(deposit.maturity_date)})` : ''}
          </div>
        )}
      </div>
      <div className="amount account-card__balance">
        {account.type === 'brokerage' ? (
          <span className="account-card__split">
            <span>Cash {formatMoney(account.balance, account.currency)}</span>
            <span>Holdings {formatMoney(account.holdings_value ?? 0, 'INR')}</span>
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
