import { useState } from 'react'
import Modal from '../ui/Modal.jsx'

// "Approve all model reads (N)": the backlog of messages only the model read. The sheet states the count; the server
// approves only the plain ones (no duplicate, transfer, doubt or missing field), each as a clean approval.
export default function ModelReadsBar({ count, onApprove }) {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (count <= 0) return null

  async function approve() {
    setBusy(true)
    setError('')
    try {
      await onApprove()
      setConfirming(false)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not approve these.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="review-bulk">
      <p className="review-bulk__text">
        {count} {count === 1 ? 'message was' : 'messages were'} read by the model with every field found.
      </p>
      <button type="button" className="btn btn-secondary" onClick={() => setConfirming(true)}>
        Approve all model reads ({count})
      </button>
      {confirming && (
        <Modal title="Approve all model reads?" onClose={() => !busy && setConfirming(false)}>
          <p>
            Approve {count} {count === 1 ? 'transaction' : 'transactions'} the model read from your messages? They will
            count towards your balance and spending. Anything with a possible duplicate, a possible transfer, a doubt or
            a missing field stays in Review.
          </p>
          <p className="settings-hint">
            Approving them all at once counts at most one approval per sender towards trusting that sender. Trust comes
            from approving messages one by one.
          </p>
          {error && <div className="form-error">{error}</div>}
          <div className="modal__actions">
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setConfirming(false)}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" disabled={busy} onClick={approve}>
              {busy ? 'Approving…' : `Approve ${count}`}
            </button>
          </div>
        </Modal>
      )}
    </div>
  )
}
