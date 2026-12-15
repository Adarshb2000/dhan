import { useCallback, useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { Link } from 'react-router-dom'
import { findPaymentForTask, getAiTask, notStatementTask, reprocessAiTask, retryAiTask, sendAiTaskToReview, undoDuplicateTask, undoTransferTask } from '../../api/ai.js'
import { restoreReceiptExpense } from '../../api/deposits.js'
import OpenMail from '../../components/review/OpenMail.jsx'
import ReceiptViewer from '../../components/review/ReceiptViewer.jsx'
import Modal from '../../components/ui/Modal.jsx'
import Skeleton from '../../components/ui/Skeleton.jsx'
import { useToast } from '../../context/ToastContext.jsx'
import { formatWhen } from '../../mail/format.js'
import { STAGE_LABEL, describe, linkFor, readRows, stageOf } from './model.js'

const TOASTS = {
  to_review: 'Sent to Review',
  find_payment: 'Matched to its payment, or waiting for it',
  undo_duplicate: 'Kept as its own transaction, check it in Review',
  undo_transfer: 'Separated from the transfer, check it in Review',
  restore_expense: 'The expense is back, check it in Review',
}

// The side panel (a bottom sheet on a phone) of one item: what was read, where it went, the mail or receipt it came
// from, and everything that can be done with it.
export default function ItemPanel({ taskId, onClose, onChanged }) {
  const toast = useToast()
  const [task, setTask] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [receipt, setReceipt] = useState(false)

  const load = useCallback(async (signal) => {
    try {
      const next = await getAiTask(taskId, { signal })
      if (!signal?.aborted) {
        setTask(next)
        setError('')
      }
    } catch {
      if (!signal?.aborted) setError('Could not load this item.')
    }
  }, [taskId])

  useEffect(() => {
    const ctl = new AbortController()
    load(ctl.signal)
    return () => ctl.abort()
  }, [load])

  async function run(kind) {
    setBusy(true)
    try {
      if (kind === 'retry') {
        await retryAiTask(task.id)
        toast.success('Queued again')
      } else {
        const call = { to_review: sendAiTaskToReview, find_payment: findPaymentForTask, undo_duplicate: undoDuplicateTask, undo_transfer: undoTransferTask, restore_expense: restoreReceiptExpense, not_statement: notStatementTask }[kind] || reprocessAiTask
        const next = await call(task.id)
        toast.success(
          TOASTS[kind] ||
            (kind === 'not_statement'
              ? task.type === 'receipt' ? 'Queued again as a receipt' : next?.outcome === 'review' ? 'Sent to Review' : 'Booked'
              : 'Queued again'),
        )
      }
      await load()
      onChanged()
    } catch (err) {
      toast.fromError(err, kind === 'retry' ? 'Could not retry.' : 'Could not do that.')
    } finally {
      setBusy(false)
    }
  }

  const state = task ? describe(task) : null
  const stage = task ? stageOf(task) : null
  const link = task ? linkFor(task) : null
  const rows = task ? readRows(task) : []
  const actions = task?.actions || []
  const panel = task?.panel || {}
  const name = task?.summary || 'Item'
  const reminder = task?.parsed_result?.unlinked_reason === 'upcoming_debit_notice'

  return (
    <>
      <Modal title={name} size="side" onClose={onClose}>
        {error && <p role="alert" className="upload-error">{error}</p>}
        {!task && !error && <Skeleton count={3} height={48} />}
        {task && (
          <div className="panel">
            <div className={`panel__state st st--${stage}`}>
              <span className="panel__badge">
                <span className="panel__badge-dot" aria-hidden="true" />
                {STAGE_LABEL[stage]}
              </span>
              <p className={`panel__text panel__text--${state.tone}`}>{state.text}</p>
              <p className="panel__when">Sent in {formatWhen(task.created_at)}</p>
            </div>

            {state.details && (
              <details className="panel__error">
                <summary>Details</summary>
                <p>{state.details}</p>
              </details>
            )}

            <section className="panel__section" aria-labelledby="panel-read">
              <h3 id="panel-read" className="panel__heading">What was read</h3>
              {rows.length > 0 ? (
                <dl className="panel__fields">
                  {rows.map(([label, value]) => (
                    <div key={label}>
                      <dt>{label}</dt>
                      <dd>{value}</dd>
                    </div>
                  ))}
                </dl>
              ) : (
                <p className="panel__none">{task.status === 'completed' ? 'Nothing could be read from it.' : 'Not read yet.'}</p>
              )}
            </section>

            {(panel.inbox_message_id || panel.mail_gone || task.type === 'receipt' || link) && (
              <section className="panel__section" aria-labelledby="panel-go">
                <h3 id="panel-go" className="panel__heading">Where it came from and went</h3>
                <div className="panel__links">
                  {panel.inbox_message_id && (
                    <OpenMail messageId={panel.inbox_message_id} className="btn btn-secondary" label="Open the mail" ariaLabel={`Open the mail for ${name}`} />
                  )}
                  {panel.mail_gone && <p className="panel__none">The mail is no longer in Inbox.</p>}
                  {task.type === 'receipt' && (
                    <button type="button" className="btn btn-secondary" onClick={() => setReceipt(true)}>
                      View the receipt
                    </button>
                  )}
                  {link && (
                    <Link className="btn btn-secondary" to={link.to}>
                      {link.label}
                    </Link>
                  )}
                </div>
              </section>
            )}

            {(task.outcome === 'failed' || actions.length > 0) && (
              <section className="panel__section" aria-labelledby="panel-do">
                <h3 id="panel-do" className="panel__heading">What you can do</h3>
                <div className="panel__actions">
                  {task.outcome === 'failed' && (
                    <button type="button" className="btn btn-primary" disabled={busy} aria-label={`Retry ${name}`} onClick={() => run('retry')}>
                      Retry
                    </button>
                  )}
                  {actions.includes('to_review') && (
                    <button type="button" className="btn btn-secondary" disabled={busy} aria-label={`Send ${name} to Review`} onClick={() => run('to_review')}>
                      Send to Review
                    </button>
                  )}
                  {actions.includes('find_payment') && (
                    <button type="button" className="btn btn-secondary" disabled={busy} aria-label={`Find the payment for ${name}`} onClick={() => run('find_payment')}>
                      Find its payment
                    </button>
                  )}
                  {actions.includes('undo_duplicate') && (
                    <button type="button" className="btn btn-secondary" disabled={busy} aria-label={`Keep ${name} as its own transaction`} onClick={() => run('undo_duplicate')}>
                      Not the same, keep both
                    </button>
                  )}
                  {actions.includes('undo_transfer') && (
                    <button type="button" className="btn btn-secondary" disabled={busy} aria-label={`Undo the transfer ${name} was paired into`} onClick={() => run('undo_transfer')}>
                      Undo the transfer
                    </button>
                  )}
                  {actions.includes('restore_expense') && (
                    <button type="button" className="btn btn-secondary" disabled={busy} aria-label={`Bring back the receipt expense that ${name} was set aside from`} onClick={() => run('restore_expense')}>
                      Bring back the expense
                    </button>
                  )}
                  {actions.includes('not_statement') && (
                    <button
                      type="button"
                      className="btn btn-secondary"
                      disabled={busy}
                      aria-label={task.type === 'receipt' ? `Not a statement: read ${name} as a receipt` : `${reminder ? 'Not a reminder' : 'Not a statement'}: book ${name}`}
                      onClick={() => run('not_statement')}
                    >
                      {task.type === 'receipt' ? 'Not a statement: read it as a receipt' : `${reminder ? 'Not a reminder' : 'Not a statement'}: book it`}
                    </button>
                  )}
                  {actions.includes('reprocess') && (
                    <button type="button" className="btn btn-secondary" disabled={busy} aria-label={`Process ${name} again`} onClick={() => run('reprocess')}>
                      Process again
                    </button>
                  )}
                  {actions.includes('add_account') && task.add_account_last_four && (
                    <Link className="btn btn-secondary" to={`/accounts?last_four=${encodeURIComponent(task.add_account_last_four)}`}>
                      Add account ending {task.add_account_last_four}
                    </Link>
                  )}
                </div>
              </section>
            )}
          </div>
        )}
      </Modal>
      {receipt && createPortal(<ReceiptViewer taskId={taskId} onClose={() => setReceipt(false)} />, document.body)}
    </>
  )
}
