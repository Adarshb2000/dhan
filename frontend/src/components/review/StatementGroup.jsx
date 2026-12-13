import { Children, useEffect, useState } from 'react'
import Modal from '../ui/Modal.jsx'
import '../statements/Statements.css'

const PAGE = 50

// One bank statement import in Review: "HDFC statement, 312 rows". Collapsed by default (a statement can be
// hundreds of rows) and shown 50 rows at a time; Approve all is one server-side request for this import's
// pending rows only. ``unsaved`` is how many of its rows have an edit form with changes not yet saved.
export default function StatementGroup({ group, unsaved = 0, onApproveAll, revealIndex = null, children }) {
  const [open, setOpen] = useState(false)
  const [shown, setShown] = useState(PAGE)
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const count = group.items.length
  const rows = Children.toArray(children)

  // A link to one of its rows opens the group far enough to show that row.
  useEffect(() => {
    if (revealIndex === null || revealIndex < 0) return
    setOpen(true)
    setShown((n) => Math.max(n, revealIndex + 1))
  }, [revealIndex])

  async function approve() {
    setBusy(true)
    setError('')
    try {
      // The approved rows leave the list, which closes any open edit form with them.
      await onApproveAll(group)
      setConfirming(false)
    } catch (err) {
      setConfirming(false)
      setError(err.response?.data?.detail || 'Could not approve this statement.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="statement-group glass">
      <div className="statement-group__head">
        <button type="button" className="statement-group__title" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          <strong>
            {group.label}, {count} {count === 1 ? 'row' : 'rows'}
          </strong>
          <span>{open ? 'Hide rows' : 'Show rows'}</span>
        </button>
        <button type="button" className="btn btn-primary" disabled={busy} onClick={() => setConfirming(true)}>
          Approve all
        </button>
      </div>
      {error && (
        <div className="form-error" role="alert">
          {error}
        </div>
      )}
      {open && (
        <div className="statement-group__rows">
          {rows.slice(0, shown)}
          {rows.length > shown && (
            <button type="button" className="btn btn-secondary" onClick={() => setShown((n) => n + PAGE)}>
              Show {Math.min(PAGE, rows.length - shown)} more
            </button>
          )}
        </div>
      )}
      {confirming && (
        <Modal title="Approve all?" onClose={() => setConfirming(false)}>
          <p>
            Approve all {count} {count === 1 ? 'row' : 'rows'} of the {group.label}? They will count towards your balance and spending.
          </p>
          {unsaved > 0 && (
            <p className="review-card__notice" role="alert">
              {unsaved} {unsaved === 1 ? 'row has' : 'rows have'} unsaved edits; they will be discarded.
            </p>
          )}
          <div style={{ display: 'flex', gap: 'var(--space-3)', marginTop: 'var(--space-4)' }}>
            <button type="button" className="btn btn-secondary btn-block" disabled={busy} onClick={() => setConfirming(false)}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary btn-block" disabled={busy} onClick={approve}>
              {busy ? 'Approving…' : 'Approve all'}
            </button>
          </div>
        </Modal>
      )}
    </section>
  )
}
