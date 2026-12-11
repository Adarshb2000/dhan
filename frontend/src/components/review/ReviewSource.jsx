import { formatDate } from '../../utils/format.js'
import OpenMail from './OpenMail.jsx'

// Where a Review item came from, so it can be checked by hand. A mail is only a link: it stays sealed and opens
// in a dialog over Review, which asks for the unlock the user already knows (once per tab). onViewReceipt (optional) adds a
// "View receipt" button when the source is, or came with, a receipt.
export default function ReviewSource({ origin, title, onViewReceipt }) {
  if (!origin || origin.kind === 'manual') return null
  const name = title || 'this item'
  const file = origin.filename
  let body = null
  if (origin.kind === 'mail') {
    body = origin.inbox_message_id ? (
      <OpenMail
        messageId={origin.inbox_message_id}
        className="link-btn review-source__link"
        label={`Open the mail${file ? ` (${file})` : ''}`}
        ariaLabel={`Open the mail${file ? ` (${file})` : ''} for ${name}`}
      />
    ) : (
      <span>The mail is no longer in Inbox</span>
    )
  } else if (origin.kind === 'sms') {
    body = (
      <>
        {origin.sms_text ? (
          <blockquote className="review-source__quote">{origin.sms_text}</blockquote>
        ) : (
          <span>The text is no longer kept</span>
        )}
        <span className="review-source__meta">
          {[origin.sms_sender, origin.received_at ? `received ${formatDate(origin.received_at)}` : null].filter(Boolean).join(' · ')}
        </span>
      </>
    )
  } else if (origin.kind === 'statement') {
    body = file ? (
      <span>
        Statement {file}
        {origin.statement_line ? `, row ${origin.statement_line}` : ''}
        {origin.statement_page ? `, page ${origin.statement_page}` : ''}
      </span>
    ) : (
      <span>A bank statement that is no longer in paisa</span>
    )
  } else if (origin.kind === 'receipt') {
    body = <span>Receipt {file}</span>
  }
  return (
    <div className="review-source">
      <span className="review-source__label">Source</span>
      {body}
      {onViewReceipt && origin.receipt_task_id && (
        <button
          type="button"
          className="btn btn-secondary review-source__view"
          aria-label={`View receipt for ${name}`}
          onClick={() => onViewReceipt(origin.receipt_task_id, null)}
        >
          View receipt
        </button>
      )}
    </div>
  )
}
