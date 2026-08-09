import { Link } from 'react-router-dom'
import { accountTypeMeta } from './accountTypes.js'
import { formatMoney } from '../../utils/format.js'

export default function AccountCard({ account }) {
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
      <div className="account-card__balance">{formatMoney(account.balance, account.currency)}</div>
    </Link>
  )
}
