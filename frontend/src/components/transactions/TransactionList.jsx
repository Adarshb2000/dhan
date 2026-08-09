import { Link } from 'react-router-dom'
import { dateKey, formatDate, formatMoney } from '../../utils/format.js'

const TYPE_GLYPHS = { expense: '−', income: '+', transfer: '⇄' }

function groupByDate(transactions) {
  const groups = []
  for (const tx of transactions) {
    const key = dateKey(tx.date)
    const last = groups[groups.length - 1]
    if (last && last.key === key) {
      last.items.push(tx)
    } else {
      groups.push({ key, items: [tx] })
    }
  }
  return groups
}

export default function TransactionList({ transactions }) {
  if (transactions.length === 0) {
    return <p className="muted">No transactions match your filters.</p>
  }

  return (
    <div className="transaction-list">
      {groupByDate(transactions).map((group) => (
        <div key={group.key} className="transaction-group">
          <div className="transaction-group__date">{formatDate(group.key)}</div>
          <div className="transaction-group__items glass">
            {group.items.map((tx) => (
              <Link
                key={tx.id}
                to={`/transactions/${tx.id}`}
                className={`transaction-row transaction-row--${tx.type}`}
              >
                <span className="transaction-row__glyph" aria-hidden="true">
                  {TYPE_GLYPHS[tx.type]}
                </span>
                <div className="transaction-row__body">
                  <div className="transaction-row__desc">{tx.description}</div>
                  <div className="transaction-row__meta">
                    {tx.category_name && <span className="transaction-row__badge">{tx.category_name}</span>}
                    <span className="transaction-row__account">{tx.source_account_name || tx.destination_account_name}</span>
                  </div>
                </div>
                <span className={`transaction-row__amount transaction-row__amount--${tx.type}`}>
                  {tx.type === 'expense' ? '−' : tx.type === 'income' ? '+' : ''}
                  {formatMoney(tx.total_amount, tx.currency)}
                </span>
              </Link>
            ))}
          </div>
        </div>
      ))}
    </div>
  )
}
