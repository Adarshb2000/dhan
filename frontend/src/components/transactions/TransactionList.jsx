import { Link } from 'react-router-dom'
import { dateKey, formatDate } from '../../utils/format.js'
import { formatDefaultEquivalent, formatMoney } from '../../utils/money.js'
import SwipeActions from '../ui/SwipeActions.jsx'
import EmptyState from '../ui/EmptyState.jsx'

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

export default function TransactionList({ transactions, defaultCurrency, onEdit, onDelete, onAdd }) {
  if (transactions.length === 0) {
    return (
      <EmptyState
        title="No transactions"
        hint="Nothing here yet, or nothing matches your filters."
        actionLabel="Add transaction"
        onAction={onAdd}
      />
    )
  }

  return (
    <div className="transaction-list">
      {groupByDate(transactions).map((group) => (
        <div key={group.key} className="transaction-group">
          <div className="transaction-group__date">{formatDate(group.key)}</div>
          <div className="transaction-group__items card card--flush">
            {group.items.map((tx) => (
              <SwipeActions key={tx.id} layout="row" onEdit={() => onEdit(tx)} onDelete={() => onDelete(tx)}>
              <Link
                to={`/transactions/${tx.id}`}
                className={`transaction-row transaction-row--${tx.type}`}
              >
                <span className="transaction-row__glyph" aria-hidden="true">
                  {TYPE_GLYPHS[tx.type]}
                </span>
                <div className="transaction-row__body">
                  <div className="transaction-row__desc">{tx.title || tx.description}</div>
                  <div className="transaction-row__meta">
                    {tx.category_name && <span className="chip" title={tx.category_name}>
                        {tx.category_icon && <span className="icon-emoji" aria-hidden="true">{tx.category_icon}</span>}
                        {tx.category_name}
                      </span>}
                    <span className="transaction-row__account">{tx.source_account_name || tx.destination_account_name}</span>
                  </div>
                </div>
                <span className={`amount transaction-row__amount transaction-row__amount--${tx.type}`}>
                  {tx.type === 'expense' ? '−' : tx.type === 'income' ? '+' : ''}
                  {formatMoney(tx.total_amount, tx.currency)}
                  <span className="transaction-row__native">
                    {formatDefaultEquivalent(tx.amount_in_default, tx.currency, defaultCurrency)}
                  </span>
                </span>
              </Link>
              </SwipeActions>
            ))}
          </div>
        </div>
      ))}
    </div>
  )
}
