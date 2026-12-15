import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { findPaymentForTask } from '../api/ai.js'
import { getMailMessage } from '../api/mail.js'
import MailKeyGate from '../components/mail/MailKeyGate.jsx'
import MailMessageView from '../components/mail/MailMessageView.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { outcomeLink } from '../mail/format.js'
import '../components/mail/Inbox.css'

// What became of the mail, and "Find its payment" when it is a dismissed order or receipt mail.
function OutcomeLine({ id }) {
  const toast = useToast()
  const [message, setMessage] = useState(null)
  const [busy, setBusy] = useState(false)
  const load = useCallback(() => getMailMessage(id).then(setMessage), [id])

  useEffect(() => {
    load().catch(() => setMessage(null))
  }, [load])

  if (!message || message.locked) return null
  const link = outcomeLink(message.outcome)

  async function find() {
    setBusy(true)
    try {
      await findPaymentForTask(message.task_id)
    } catch (err) {
      toast.fromError(err, 'Could not do that.')
      setBusy(false)
      return
    }
    try {
      const fresh = await getMailMessage(id)
      setMessage(fresh)
      toast.success(fresh.summary)
    } catch {
      // filed, but the line could not be refreshed: the next visit shows its state
      setMessage((m) => (m ? { ...m, can_find_payment: false } : m))
      toast.success('Done. Reload the page to see its new state.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="inbox-actions inbox-outcome">
      {link ? (
        <Link to={link} className="inbox-chip">
          {message.summary}
        </Link>
      ) : (
        <span className="inbox-chip">{message.summary}</span>
      )}
      {message.can_find_payment && (
        <button type="button" className="btn btn-secondary" disabled={busy} onClick={find}>
          Find its payment
        </button>
      )}
    </div>
  )
}

export default function InboxMessage() {
  const [params] = useSearchParams()
  const { id } = useParams()
  const navigate = useNavigate()
  return (
    <div className="page-container page-container--narrow">
      <div className="inbox-header">
        <h1 className="page-title">Message</h1>
        {params.get('from') === 'review' && (
          <Link to="/review" className="btn btn-secondary">
            Back to Review
          </Link>
        )}
        <Link to="/inbox" className="btn btn-secondary">
          Back to inbox
        </Link>
      </div>
      <MailKeyGate>
        {(mailKey) => (
          <>
            <OutcomeLine id={id} />
            <MailMessageView
              id={id}
              mailKey={mailKey}
              hint={params.get('hint') === 'password'}
              onDeleted={() => navigate('/inbox', { replace: true })}
            />
          </>
        )}
      </MailKeyGate>
    </div>
  )
}
