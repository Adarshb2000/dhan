import { useState } from 'react'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import Modal from '../ui/Modal.jsx'
import ReviewSource from './ReviewSource.jsx'

export default function AutoMergedCard({ item, onUndo, onViewReceipt }) {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const tx = item.transaction
  const receipt = item.receipt
  // An order mail (Phase 22.21) has no file: the mail itself is the source, opened from the Source line.
  const orderMail = Boolean(receipt.order_mail)
  const noun = orderMail ? 'Order mail' : 'Receipt'

  async function undo() {
    setBusy(true)
    setError('')
    try {
      await onUndo(item)
      setConfirming(false)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not undo the merge.')
      setBusy(false)
    }
  }

  return (
    <article className="review-card glass animate-fade-in">
      <div className="review-card__head">
        <span className="review-badge-source">{noun}</span>
        <span className="review-card__notice">Auto-merged {item.merged_at ? formatDate(item.merged_at) : ''}</span>
      </div>
      <div className="review-card__target">
        <strong>Transaction: {tx ? tx.description : 'no longer available'}</strong>
        {tx && (
          <span>
            {formatMoney(tx.total_amount, tx.currency)} · {formatDate(tx.date)} · {tx.account_name || 'No account'}
          </span>
        )}
      </div>
      <div className="review-card__target">
        <strong>
          {noun}: {receipt.store_name || receipt.filename || noun}
        </strong>
        <span>
          {receipt.total_amount != null ? formatMoney(receipt.total_amount, receipt.currency || tx?.currency) : '—'}
          {receipt.date ? ` · ${formatDate(receipt.date)}` : ''}
          {orderMail ? '' : ` · ${(receipt.items || []).length} items`}
        </span>
      </div>
      <ReviewSource origin={item.origin} title={receipt.store_name || receipt.filename} />
      {item.joined > 0 && (
        <div className="review-card__notice">
          {item.joined} more {item.joined === 1 ? 'item' : 'items'} about the same purchase {item.joined === 1 ? 'is' : 'are'} on this transaction.
          Undo brings {item.joined === 1 ? 'it' : 'them'} back too.
        </div>
      )}
      {error && !confirming && (
        <div className="review-card__error" role="alert">
          {error}
        </div>
      )}
      <div className="review-card__actions">
        {/* An order mail has no file to view: "Open the mail" is on its Source line above. */}
        {!orderMail && (
          <button type="button" className="btn btn-secondary" onClick={() => onViewReceipt(item.task_id, tx)}>
            View receipt
          </button>
        )}
        {tx && (
          <button type="button" className="btn btn-secondary" onClick={() => setConfirming(true)}>
            Undo merge
          </button>
        )}
      </div>
      {confirming && (
        <Modal title="Undo merge?" onClose={() => !busy && setConfirming(false)}>
          <p>
            {orderMail
              ? 'The transaction goes back to the description, line items and status it had before the order mail was merged. The order mail waits for its payment again.'
              : 'The transaction goes back to the line items and status it had before the receipt was merged. The receipt returns to the review queue.'}
          </p>
          {error && <div className="form-error">{error}</div>}
          <div className="modal__actions">
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setConfirming(false)}>
              Keep merge
            </button>
            <button type="button" className="btn btn-primary" disabled={busy} onClick={undo}>
              {busy ? 'Undoing…' : 'Undo merge'}
            </button>
          </div>
        </Modal>
      )}
    </article>
  )
}
