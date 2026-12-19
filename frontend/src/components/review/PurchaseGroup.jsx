import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import ReviewSource from './ReviewSource.jsx'

const SOURCE_LABEL = { email: 'Mail', receipt: 'Receipt', order_mail: 'Order mail' }

// The other mails and receipts about the purchase of a card (Phase 22.27). Sure: the card's buttons act on all of them. Not
// sure: the owner says whether they are one purchase; "Separate" takes one out either way.
export default function PurchaseGroup({ group, currency, busy, onSeparate, onViewReceipt }) {
  if (!group) return null
  const n = group.members.length
  return (
    <section className="review-purchase" aria-label={group.sure ? 'The same purchase' : 'Maybe the same purchase'}>
      <p className="review-purchase__title">
        {group.sure
          ? `The same purchase as ${n} other ${n === 1 ? 'item' : 'items'}. What you choose here counts for all of them.`
          : `Is this one purchase or ${n + 1}? The shop and the amount are the same, but no order number tells.`}
      </p>
      <ul className="review-purchase__list">
        {group.members.map((m) => {
          const name = m.description || SOURCE_LABEL[m.source]
          return (
            <li key={m.task_id} className="review-purchase__item">
              <div className="review-purchase__facts">
                <span className="review-badge-source">{SOURCE_LABEL[m.source]}</span>
                <span className="review-purchase__name">{name}</span>
                <span>
                  {m.amount != null ? formatMoney(m.amount, m.currency || currency) : ''}
                  {m.date ? ` · ${formatDate(m.date)}` : ''}
                </span>
              </div>
              <ReviewSource
                origin={m.origin ? { ...m.origin, receipt_task_id: m.receipt_task_id } : m.origin}
                title={name}
                onViewReceipt={onViewReceipt}
              />
              <button
                type="button"
                className="btn btn-secondary review-purchase__separate"
                disabled={busy}
                aria-label={`Separate ${SOURCE_LABEL[m.source].toLowerCase()} ${name}`}
                onClick={() => onSeparate(m)}
              >
                Separate
              </button>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
