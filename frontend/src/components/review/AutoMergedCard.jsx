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
        <span className="review-badge-source">Receipt</span>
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
        <strong>Receipt: {receipt.store_name || receipt.filename || 'Receipt'}</strong>
        <span>
          {receipt.total_amount != null ? formatMoney(receipt.total_amount, receipt.currency || tx?.currency) : '—'}
          {receipt.date ? ` · ${formatDate(receipt.date)}` : ''} · {(receipt.items || []).length} items
        </span>
      </div>
      <ReviewSource origin={item.origin} title={receipt.store_name || receipt.filename} />
      {error && !confirming && (
        <div className="review-card__error" role="alert">
          {error}
        </div>
      )}
      <div className="review-card__actions">
        <button type="button" className="btn btn-secondary" onClick={() => onViewReceipt(item.task_id, tx)}>
          View receipt
        </button>
        {tx && (
          <button type="button" className="btn btn-secondary" onClick={() => setConfirming(true)}>
            Undo merge
          </button>
        )}
      </div>
      {confirming && (
        <Modal title="Undo merge?" onClose={() => !busy && setConfirming(false)}>
          <p>
            The transaction goes back to the line items and status it had before the receipt was merged. The
            receipt returns to the review queue.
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
