import { useState } from 'react'
import { Link } from 'react-router-dom'
import { getImport } from '../../api/investments.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'

const SOURCE_LABEL = { email_statement: 'Email statement', email_cas: 'Email CAS' }

export default function StatementsToReview({ imports, lockedCount = 0, accounts, onOpen }) {
  const toast = useToast()
  const [opening, setOpening] = useState(null)
  const shown = imports.filter((i) => i.status === 'pending_review')
  const locked = lockedCount
  if (shown.length === 0 && locked === 0) return null

  async function open(item) {
    setOpening(item.id)
    try {
      onOpen(await getImport(item.id))
    } catch (err) {
      toast.fromError(err, 'Could not open this statement.')
    } finally {
      setOpening(null)
    }
  }

  return (
    <section aria-label="Statements to review">
      <div className="section-head">
        <h2 className="section-head__title">Statements to review</h2>
      </div>
      <div className="statements">
        {locked > 0 && (
          <Link to="/review" className="statement card">
            <span className="statement__title">
              {locked === 1 ? '1 document needs a password' : `${locked} documents need a password`}
            </span>
            <span className="statement__meta">Open Review to unlock</span>
          </Link>
        )}
        {shown.map((item) => (
            <div key={item.id} className="statement card">
              <span className="statement__title">{item.email_subject || item.filename}</span>
              <span className="statement__meta">
                {SOURCE_LABEL[item.source] || item.source}
                {item.section_label ? ` · ${item.section_label}` : ''} · {item.row_count} holdings · as of{' '}
                {formatDate(item.as_of)}
                {item.account_id
                  ? ` · ${accounts.find((a) => a.id === item.account_id)?.name || 'account'}`
                  : ' · account not matched'}
              </span>
              <button type="button" className="btn btn-primary" disabled={opening === item.id} onClick={() => open(item)}>
                Review
              </button>
            </div>
        ))}
      </div>
    </section>
  )
}
