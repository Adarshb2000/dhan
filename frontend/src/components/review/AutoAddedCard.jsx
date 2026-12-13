import { useState } from 'react'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import ReviewSource from './ReviewSource.jsx'

// A transaction a trusted sender's message added without Review. "Send back to Review" ends that sender's trust.
// A "wallet_pair" is a wallet mail and the card or bank debit that paid for it, merged by themselves: "Undo merge" separates them.
export default function AutoAddedCard({ item, onUndo, onViewReceipt }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const tx = item.transaction

  async function undo() {
    setBusy(true)
    setError('')
    try {
      await onUndo(item)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not send it back.')
      setBusy(false)
    }
  }

  return (
    <article className="review-card glass animate-fade-in">
      <div className="review-card__head">
        <span className="review-badge-source">
          {item.kind === 'wallet_pair' ? 'Wallet pair' : tx.ai_source === 'email' ? 'Email' : 'SMS'}
        </span>
        <span className="review-card__notice">{item.reason}</span>
      </div>
      <div className="review-card__target">
        <strong>{tx.description}</strong>
        <span>
          {formatMoney(tx.total_amount, tx.currency)} · {formatDate(tx.date)} · {tx.account_name || 'No account'}
        </span>
      </div>
      <ReviewSource origin={item.origin} title={tx.description} onViewReceipt={onViewReceipt} />
      {error && (
        <div className="review-card__error" role="alert">
          {error}
        </div>
      )}
      {item.can_undo ? (
        <div className="review-card__actions">
          <button type="button" className="btn btn-secondary" disabled={busy} onClick={undo}>
            {busy ? 'Working…' : item.kind === 'wallet_pair' ? 'Undo merge' : 'Send back to Review'}
          </button>
        </div>
      ) : (
        <p className="settings-hint">{item.note}</p>
      )}
    </article>
  )
}
