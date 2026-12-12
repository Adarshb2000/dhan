import { useState } from 'react'
import { Link } from 'react-router-dom'
import OpenMail from '../review/OpenMail.jsx'
import ReceiptViewer from '../review/ReceiptViewer.jsx'
import { formatDate } from '../../utils/format.js'

// What opens a Sources row on the transaction page: the mail (a dialog that asks for the unlock the user already
// knows), the receipt, the statement import, or the stored text of an SMS. A source that is gone says so.
export default function SourceOpen({ origin, transaction }) {
  const [viewing, setViewing] = useState(false)
  const [showText, setShowText] = useState(false)
  if (!origin) return null
  const receiptId = origin.receipt_task_id
  let body = null

  if (origin.kind === 'mail') {
    body = origin.inbox_message_id ? (
      <OpenMail
        messageId={origin.inbox_message_id}
        className="btn btn-secondary source-open__btn"
        label="Open the mail"
        ariaLabel={`Open the mail${origin.filename ? ` (${origin.filename})` : ''}`}
      />
    ) : (
      <span className="muted source-open__gone">The mail is no longer in Inbox</span>
    )
  } else if (origin.kind === 'sms') {
    body = origin.gone ? (
      <span className="muted source-open__gone">The text message is no longer kept</span>
    ) : origin.sms_text ? (
      <>
        <button type="button" className="btn btn-secondary source-open__btn" aria-expanded={showText} onClick={() => setShowText((s) => !s)}>
          {showText ? 'Hide the text' : 'Show the text'}
        </button>
        {showText && (
          <blockquote className="source-open__quote">
            {origin.sms_text}
            <span className="source-open__meta">
              {[origin.sms_sender, origin.received_at ? `received ${formatDate(origin.received_at)}` : null].filter(Boolean).join(' · ')}
            </span>
          </blockquote>
        )}
      </>
    ) : (
      <span className="muted source-open__gone">The text is no longer kept</span>
    )
  } else if (origin.kind === 'statement') {
    const detail = [origin.filename, origin.statement_line ? `row ${origin.statement_line}` : null, origin.statement_page ? `page ${origin.statement_page}` : null]
      .filter(Boolean)
      .join(', ')
    body = origin.statement_import_id ? (
      <Link className="btn btn-secondary source-open__btn" to={`/upload/statement/${origin.statement_import_id}`}>
        Open the statement{detail ? ` (${detail})` : ''}
      </Link>
    ) : (
      <span className="muted source-open__gone">The statement is no longer in paisa</span>
    )
  } else if (origin.kind === 'receipt') {
    body = receiptId ? null : <span className="muted source-open__gone">The receipt is no longer in paisa</span>
  } else {
    return null
  }

  return (
    <div className="source-open">
      {body}
      {receiptId && (
        <button type="button" className="btn btn-secondary source-open__btn" onClick={() => setViewing(true)}>
          View receipt{origin.filename && origin.kind === 'receipt' ? ` (${origin.filename})` : ''}
        </button>
      )}
      {viewing && <ReceiptViewer taskId={receiptId} transaction={transaction} onClose={() => setViewing(false)} />}
    </div>
  )
}
