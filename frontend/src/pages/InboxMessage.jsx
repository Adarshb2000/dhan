import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import MailKeyGate from '../components/mail/MailKeyGate.jsx'
import MailMessageView from '../components/mail/MailMessageView.jsx'
import '../components/mail/Inbox.css'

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
          <MailMessageView
            id={id}
            mailKey={mailKey}
            hint={params.get('hint') === 'password'}
            onDeleted={() => navigate('/inbox', { replace: true })}
          />
        )}
      </MailKeyGate>
    </div>
  )
}
