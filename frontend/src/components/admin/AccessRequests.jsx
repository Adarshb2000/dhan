import { useEffect, useState } from 'react'
import { dismissRequest, handleRequest } from '../../api/admin.js'
import { useAccessRequests } from '../../context/AccessRequestsContext.jsx'
import { useToast } from '../../context/ToastContext.jsx'
import LinkNotice from './LinkNotice.jsx'
import { copyText, formatWhen } from '../../mail/format.js'
import { handoffMail } from '../../utils/handoffMail.js'

// A click on a link opens the mail app without leaving the page. Browsers without one do nothing, so the message
// also stays on the page.
function openMailApp(href) {
  const link = document.createElement('a')
  link.href = href
  link.click()
}

function Message({ kind, username, mail, onClose }) {
  const toast = useToast()

  async function copy() {
    if (await copyText(mail.body)) toast.success('Message copied')
    else toast.error('Could not copy. Select the text and copy it yourself.')
  }

  return (
    <div className="settings-card card admin-shown admin-mail" role="status">
      <p>
        {kind === 'access' ? 'Account created: ' : 'Password reset: '}
        <strong>{username}</strong>. Send this message now, the password is shown only once.
      </p>
      {mail.to ? (
        <p className="admin-mail__head">
          To: {mail.to}
          <br />
          Subject: {mail.subject}
        </p>
      ) : (
        <p className="admin-mail__head">This account has no email address. Copy the message and send it another way.</p>
      )}
      <pre className="admin-mail__body">{mail.body}</pre>
      <div className="admin-actions">
        {mail.href && (
          <a className="btn btn-primary" href={mail.href}>
            Open mail app
          </a>
        )}
        <button type="button" className={mail.href ? 'btn btn-secondary' : 'btn btn-primary'} onClick={copy}>
          Copy message
        </button>
        <button type="button" className="btn btn-ghost" onClick={onClose}>
          Done
        </button>
      </div>
    </div>
  )
}

export default function AccessRequests({ onHandled }) {
  const { requests, refresh } = useAccessRequests()
  const toast = useToast()
  const [busyId, setBusyId] = useState(null)
  // Messages not sent yet. Each holds a password that cannot be shown again, so a second one never replaces the first.
  const [messages, setMessages] = useState([])
  // Requests where the admin turned the emailed link off (the default is on whenever it can be sent).
  const [noEmail, setNoEmail] = useState(() => new Set())

  useEffect(() => {
    refresh()
  }, [refresh])

  async function run(req, action) {
    setBusyId(req.id)
    try {
      if (action === 'dismiss') {
        await dismissRequest(req.id)
      } else {
        const sendEmail = req.can_email && !noEmail.has(req.id)
        const result = await handleRequest(req.id, action, { sendEmail })
        if (sendEmail) {
          const notice = {
            userId: result.user_id,
            username: result.username,
            name: result.name,
            email: result.email,
            purpose: result.purpose,
            emailed: result.emailed,
            error: result.email_error,
            link: result.link,
          }
          setMessages((list) => [{ id: req.id, notice }, ...list])
        } else {
          const mail = handoffMail(req.kind, result, window.location.origin)
          setMessages((list) => [{ id: req.id, kind: req.kind, username: result.username, mail }, ...list])
          if (mail.href) openMailApp(mail.href)
        }
        onHandled()
      }
    } catch (err) {
      toast.fromError(err, 'Could not handle this request.')
    } finally {
      await refresh()
      setBusyId(null)
    }
  }

  return (
    <section className="settings-section" aria-label="Requests">
      <h2 className="section-head__title settings-section__title">Requests</h2>
      {messages.map((m) => {
        const close = () => setMessages((list) => list.filter((x) => x.id !== m.id))
        return m.notice ? (
          <LinkNotice
            key={m.id}
            notice={m.notice}
            onChange={(notice) => setMessages((list) => list.map((x) => (x.id === m.id ? { ...x, notice } : x)))}
            onClose={close}
          />
        ) : (
          <Message key={m.id} {...m} onClose={close} />
        )
      })}
      <div className="settings-card card">
        {requests.length === 0 ? (
          <p className="settings-hint">No requests waiting.</p>
        ) : (
          <ul className="admin-list">
            {requests.map((req) => {
              const isAccess = req.kind === 'access'
              return (
                <li key={req.id} className="admin-user">
                  <div className="admin-user__head">
                    <div className="admin-user__who">
                      <strong>{isAccess ? req.name : req.username}</strong>
                      <span className="settings-hint">{isAccess ? req.email : `Typed: ${req.identifier}`}</span>
                    </div>
                    <div className="admin-badges">
                      <span className="admin-badge">{isAccess ? 'wants access' : 'forgot password'}</span>
                      <span className="settings-hint">{formatWhen(req.created_at)}</span>
                    </div>
                  </div>
                  {req.message && <p className="admin-request__message">{req.message}</p>}
                  {!isAccess && (
                    <p className="form-warning">
                      <strong>A reset permanently locks every email stored in {req.username}’s Inbox</strong> and signs them
                      out. Their accounts and transactions stay. Anyone can send this request, so check with them first.
                    </p>
                  )}
                  {req.can_email && (
                    <label className="admin-check">
                      <input
                        type="checkbox"
                        checked={!noEmail.has(req.id)}
                        onChange={(e) =>
                          setNoEmail((set) => {
                            const next = new Set(set)
                            if (e.target.checked) next.delete(req.id)
                            else next.add(req.id)
                            return next
                          })
                        }
                      />{' '}
                      Email a link to choose a password (no password is shown)
                    </label>
                  )}
                  <div className="admin-actions">
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={busyId !== null}
                      onClick={() => run(req, isAccess ? 'create-account' : 'reset-password')}
                    >
                      {isAccess ? 'Create account' : 'Reset password'}
                    </button>
                    <button type="button" className="btn btn-secondary" disabled={busyId !== null} onClick={() => run(req, 'dismiss')}>
                      Dismiss
                    </button>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </section>
  )
}
