import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { deleteMailMessage, getMailRaw } from '../api/mail.js'
import MailKeyGate from '../components/mail/MailKeyGate.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { b64decode, gunzip, openSealed } from '../crypto/mailCrypto.js'
import { formatSize, transportNote } from '../mail/format.js'
import { parseMime } from '../mail/mime.js'
import { NO_HINT, hintsForMail } from '../mail/passwordHint.js'
import { sanitizeHtml } from '../mail/sanitizeHtml.js'
import '../components/mail/Inbox.css'

// Remote images and everything else external are blocked; only inline styles and data: images work.
const FRAME_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"

function frameDocument(html) {
  return (
    `<!doctype html><meta http-equiv="Content-Security-Policy" content="${FRAME_CSP}">` +
    '<meta name="referrer" content="no-referrer">' +
    '<meta http-equiv="x-dns-prefetch-control" content="off">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1">' +
    `<style>body{font-family:sans-serif;color:#111;background:#fff;margin:8px;overflow-wrap:anywhere}</style>${sanitizeHtml(html)}`
  )
}

export default function InboxMessage() {
  const [params] = useSearchParams()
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
      <MailKeyGate>{(mailKey) => <MessageView mailKey={mailKey} />}</MailKeyGate>
    </div>
  )
}

function MessageView({ mailKey }) {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const [params] = useSearchParams()
  const wantsHint = params.get('hint') === 'password'
  const [mail, setMail] = useState(null)
  const [transport, setTransport] = useState('')
  const [failure, setFailure] = useState('')
  const [formatted, setFormatted] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  useEffect(() => {
    let cancelled = false
    async function run() {
      try {
        const { raw_sealed: sealed, transport_tls: tls } = await getMailRaw(id)
        const packed = await openSealed(mailKey.key, mailKey.publicKey, id, 'raw', b64decode(sealed))
        const parsed = parseMime(await gunzip(packed))
        if (!cancelled) {
          setMail(parsed)
          setTransport(transportNote(tls))
        }
      } catch (err) {
        if (cancelled) return
        if (err.response?.status === 410) {
          setFailure('Locked: your password was reset, so this message can no longer be opened.')
        } else if (err.response?.status === 404) {
          setFailure('This message no longer exists.')
        } else {
          setFailure('This message could not be opened.')
        }
      }
    }
    run()
    return () => {
      cancelled = true
    }
  }, [id, mailKey])

  const hints = useMemo(() => (wantsHint && mail ? hintsForMail(mail) : []), [wantsHint, mail])
  const showHtml = mail && mail.html && (formatted || !mail.text)
  const srcDoc = useMemo(() => (showHtml ? frameDocument(mail.html) : ''), [showHtml, mail])

  async function remove() {
    try {
      await deleteMailMessage(id)
      navigate('/inbox', { replace: true })
    } catch (err) {
      toast.fromError(err, 'Could not delete the message.')
    }
  }

  function download(att) {
    const url = URL.createObjectURL(new Blob([att.bytes], { type: 'application/octet-stream' }))
    const a = document.createElement('a')
    a.href = url
    a.download = att.name
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 10000)
  }

  if (failure) return <div className="glass inbox-card inbox-row__locked">{failure}</div>
  if (!mail) return <p className="inbox-note">Opening message...</p>

  return (
    <div className="glass inbox-card">
      {wantsHint && (
        <section className="inbox-hint" aria-labelledby="inbox-hint-title">
          <h2 id="inbox-hint-title" className="inbox-hint__title">Password hint from this mail</h2>
          {hints.length > 0 ? (
            <ul className="inbox-hint__list">
              {hints.map((h, i) => (
                <li key={i}>{h}</li>
              ))}
            </ul>
          ) : (
            <p>{NO_HINT}</p>
          )}
          <Link to="/review" className="link-btn inbox-hint__back">
            Back to the locked file
          </Link>
        </section>
      )}
      <dl className="inbox-headers">
        <dt>From</dt>
        <dd>{mail.headers.from}</dd>
        <dt>To</dt>
        <dd>{mail.headers.to}</dd>
        <dt>Subject</dt>
        <dd>{mail.headers.subject || '(no subject)'}</dd>
        <dt>Date</dt>
        <dd>{mail.headers.date}</dd>
      </dl>

      {transport && <p className="inbox-note">{transport}</p>}

      {showHtml ? (
        <>
          <iframe className="inbox-frame" title="Message" sandbox="" srcDoc={srcDoc} />
          <p className="inbox-note">Remote images are blocked.</p>
        </>
      ) : (
        <pre className="inbox-body">{mail.text || '(empty message)'}</pre>
      )}

      {mail.text && mail.html && (
        <div className="inbox-actions">
          <button type="button" className="btn btn-secondary" onClick={() => setFormatted((f) => !f)}>
            {formatted ? 'Show plain text' : 'Show formatted'}
          </button>
        </div>
      )}

      {mail.attachments.length > 0 && (
        <>
          <h2 className="inbox-card__title">Attachments</h2>
          <ul className="inbox-attachments">
            {mail.attachments.map((att, i) => (
              <li key={`${att.name}-${i}`}>
                <span>
                  {att.name} ({formatSize(att.size)})
                </span>
                <button type="button" className="inbox-link-btn" onClick={() => download(att)}>
                  Download
                </button>
              </li>
            ))}
          </ul>
        </>
      )}

      <div className="inbox-actions">
        {confirmDelete ? (
          <>
            <button type="button" className="inbox-link-btn inbox-link-btn--negative" onClick={remove}>
              Confirm delete
            </button>
            <button type="button" className="inbox-link-btn" onClick={() => setConfirmDelete(false)}>
              Cancel
            </button>
          </>
        ) : (
          <button type="button" className="inbox-link-btn inbox-link-btn--negative" onClick={() => setConfirmDelete(true)}>
            Delete message
          </button>
        )}
      </div>
    </div>
  )
}
