import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { getAiTask } from '../../api/ai.js'

const POLL_MS = 2000
const MAX_ERRORS = 5

const UNLINKED_TEXT = {
  pdf_locked: 'This PDF is password protected. Enter its password in Review.',
  no_account: 'Receipt read, but no account could be determined. It needs a manual review.',
  not_transaction: 'This message does not report a transaction, so nothing was created.',
  no_text: 'No text could be read from this file.',
  missing_amount: 'No total amount could be found on the receipt.',
  no_income_category: 'This is a credit but you have no income category. Add one under Income, then create it from the review queue.',
  currency_mismatch: 'The receipt currency does not match the account currency.',
}

export function describeOutcome(task) {
  const result = task.parsed_result || {}
  if (task.status === 'failed') {
    return { tone: 'error', title: 'Processing failed', detail: task.error_message || 'Unknown error' }
  }
  if (result.merge?.merged) {
    return { tone: 'success', title: 'Merged into an existing transaction', txId: task.matched_transaction_id }
  }
  if (task.matched_transaction_id) {
    return { tone: 'info', title: 'Potential match found', detail: 'It will wait in the review queue.', txId: task.matched_transaction_id }
  }
  if (task.linked_transaction_id) {
    return { tone: 'success', title: 'New transaction created', detail: 'Pending your review.', txId: task.linked_transaction_id }
  }
  const reason = result.unlinked_reason
  return {
    tone: 'warning',
    title: 'No transaction created',
    detail: UNLINKED_TEXT[reason] || reason || 'Nothing matched this receipt.',
  }
}

// Polls the task every 2s until it is completed/failed; stops on unmount.
export default function UploadStatus({ taskId, onReset }) {
  const [task, setTask] = useState(null)
  const [pollError, setPollError] = useState('')
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    let timer = null
    let stopped = false
    let errors = 0

    async function poll() {
      try {
        const next = await getAiTask(taskId, { signal: controller.signal })
        if (stopped) return
        errors = 0
        setTask(next)
        setPollError('')
        if (next.status === 'completed' || next.status === 'failed') return
      } catch (err) {
        if (stopped || controller.signal.aborted) return
        errors += 1
        if (err?.response?.status === 404 || errors >= MAX_ERRORS) {
          setPollError(
            err?.response?.status === 404 ? 'This upload could not be found.' : 'Could not check status. Please try again later.',
          )
          setFailed(true)
          return
        }
        setPollError('Could not check status, retrying...')
      }
      timer = setTimeout(poll, POLL_MS)
    }

    poll()
    return () => {
      stopped = true
      clearTimeout(timer)
      controller.abort()
    }
  }, [taskId])

  const finished = task && (task.status === 'completed' || task.status === 'failed')
  const outcome = finished ? describeOutcome(task) : null

  return (
    <div className="upload-status glass animate-fade-in" aria-live="polite">
      {!finished && !failed && (
        <>
          <p className="upload-status__title">Processing...</p>
          <p className="upload-status__detail">
            {task?.status === 'processing' ? 'Reading your receipt.' : 'Waiting in the queue.'}
          </p>
        </>
      )}
      {failed && !finished && <p className="upload-status__title upload-status__title--error">Status unavailable</p>}
      {outcome && (
        <>
          <p className={`upload-status__title upload-status__title--${outcome.tone}`}>{outcome.title}</p>
          {outcome.detail && <p className="upload-status__detail">{outcome.detail}</p>}
          {task?.parsed_result?.unlinked_reason === 'pdf_locked' && (
            <Link to="/review" className="btn btn-secondary">
              Go to Review
            </Link>
          )}
          {outcome.txId && (
            <Link to={`/transactions/${outcome.txId}`} className="btn btn-secondary">
              View transaction
            </Link>
          )}
        </>
      )}
      {pollError && <p className="upload-error">{pollError}</p>}
      {(finished || failed) && (
        <button type="button" className="btn btn-primary" onClick={onReset}>
          Upload another
        </button>
      )}
    </div>
  )
}
