import { useState } from 'react'
import { sendPasswordLink } from '../../api/admin.js'
import { useToast } from '../../context/ToastContext.jsx'
import { copyText } from '../../mail/format.js'
import { handoffMail } from '../../utils/handoffMail.js'

// What happened to an emailed set-password link. `notice` is { userId, username, name, email, purpose, emailed,
// error, link }. When the email could not be sent the admin can send it again (a new link) or pass the link on.
export default function LinkNotice({ notice, onChange, onClose }) {
  const toast = useToast()
  const [busy, setBusy] = useState(false)

  async function retry() {
    setBusy(true)
    try {
      const out = await sendPasswordLink(notice.userId, notice.purpose)
      onChange({ ...notice, emailed: out.emailed, error: out.email_error, link: out.link })
    } catch (err) {
      toast.fromError(err, 'Could not send the link.')
    } finally {
      setBusy(false)
    }
  }

  async function copyLink() {
    if (await copyText(notice.link)) toast.success('Link copied')
    else toast.error('Could not copy. Select the link and copy it yourself.')
  }

  if (notice.emailed) {
    return (
      <div className="settings-card card admin-shown" role="status">
        <p>
          {notice.purpose === 'welcome' ? 'Account created: ' : 'Password reset: '}
          <strong>{notice.username}</strong>. A link to choose a password was emailed to {notice.email}. It works once, for 24 hours.
        </p>
        <div className="admin-actions">
          <button type="button" className="btn btn-ghost" onClick={onClose}>
            Done
          </button>
        </div>
      </div>
    )
  }

  const mail = handoffMail(notice.purpose === 'welcome' ? 'access' : 'password_reset', notice, window.location.origin)
  return (
    <div className="settings-card card admin-shown admin-mail" role="alert">
      <p>
        <strong>The email could not be sent.</strong> {notice.error}. The account for <strong>{notice.username}</strong> is saved.
        Send the email again, or pass this link on yourself. It works once, for 24 hours.
      </p>
      <code className="admin-code">{notice.link}</code>
      <div className="admin-actions">
        <button type="button" className="btn btn-primary" disabled={busy} onClick={retry}>
          {busy ? 'Sending…' : 'Try again'}
        </button>
        <button type="button" className="btn btn-secondary" onClick={copyLink}>
          Copy link
        </button>
        {mail.href && (
          <a className="btn btn-secondary" href={mail.href}>
            Open mail app
          </a>
        )}
        <button type="button" className="btn btn-ghost" onClick={onClose}>
          Done
        </button>
      </div>
    </div>
  )
}
