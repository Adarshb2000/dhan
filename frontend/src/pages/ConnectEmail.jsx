import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { getMailAddress, rotateMailAddress } from '../api/mail.js'
import { useToast } from '../context/ToastContext.jsx'
import { copyText } from '../mail/format.js'
import { buildFromQuery } from '../mail/senderDomains.js'
import '../components/mail/Inbox.css'

export default function ConnectEmail() {
  const toast = useToast()
  const [info, setInfo] = useState(null)
  const [failed, setFailed] = useState(false)
  const [confirmRotate, setConfirmRotate] = useState(false)
  const [busy, setBusy] = useState(false)
  const query = buildFromQuery()

  useEffect(() => {
    getMailAddress()
      .then(setInfo)
      .catch(() => setFailed(true))
  }, [])

  async function copy(text, label) {
    if (await copyText(text)) toast.success(`${label} copied`)
    else toast.error('Could not copy. Select the text and copy it by hand.')
  }

  async function rotate() {
    setBusy(true)
    try {
      setInfo(await rotateMailAddress())
      setConfirmRotate(false)
      toast.success('New address created')
    } catch (err) {
      toast.fromError(err, 'Could not create a new address.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="page-container page-container--narrow">
      <div className="inbox-header">
        <h1 className="page-title">Connect email</h1>
        <Link to="/inbox" className="btn btn-secondary">
          Inbox
        </Link>
      </div>

      {failed && <p className="inbox-note inbox-note--error">Could not load your address. Try again later.</p>}
      {!info && !failed && <p className="inbox-note">Loading...</p>}

      {info && !info.enabled && (
        <div className="glass inbox-card">
          <h2 className="inbox-card__title">Mail is not set up on this server</h2>
          <p>
            The server admin has not turned on mail receiving. The admin can follow the self-hosting guides{' '}
            <code>docs/selfhost/mail-local.md</code> or <code>docs/selfhost/mail-cloudflare.md</code>.
          </p>
        </div>
      )}

      {info?.enabled && (
        <>
          <div className="glass inbox-card">
            <h2 className="inbox-card__title">Your paisa address</h2>
            <code className="inbox-query">{info.address}</code>
            <div className="inbox-actions">
              <button type="button" className="btn btn-primary" onClick={() => copy(info.address, 'Address')}>
                Copy address
              </button>
              {!confirmRotate && (
                <button type="button" className="btn btn-secondary" onClick={() => setConfirmRotate(true)}>
                  Get a new address
                </button>
              )}
            </div>
            {confirmRotate && (
              <>
                <p>
                  The old address stops working right away. Anything still forwarding to it will bounce until you
                  update it. Mail already received stays in your inbox.
                </p>
                <div className="inbox-actions">
                  <button type="button" className="btn btn-primary" onClick={rotate} disabled={busy}>
                    {busy ? 'Working...' : 'Yes, get a new address'}
                  </button>
                  <button type="button" className="btn btn-secondary" onClick={() => setConfirmRotate(false)}>
                    Cancel
                  </button>
                </div>
              </>
            )}
          </div>

          <div className="glass inbox-card">
            <h2 className="inbox-card__title">Gmail</h2>
            <ol>
              <li>
                In Gmail open Settings, then Forwarding and POP/IMAP, then Add a forwarding address. Paste your paisa
                address.
              </li>
              <li>
                Gmail sends a confirmation. It appears in your paisa <Link to="/inbox">Inbox</Link>: open the card at
                the top and click the link or copy the code.
              </li>
              <li>
                Create a filter that forwards only financial mail (Settings, Filters and Blocked Addresses, Create a new
                filter). Paste this into the From box, then choose Forward it to your paisa address:
                <code className="inbox-query">{query}</code>
                <span className="inbox-actions">
                  <button type="button" className="btn btn-secondary" onClick={() => copy(query, 'Filter')}>
                    Copy filter
                  </button>
                </span>
              </li>
            </ol>
            <p>
              Forwarding everything is possible but not recommended: password resets and one-time codes would also end up
              in your inbox.
            </p>
          </div>

          <div className="glass inbox-card">
            <h2 className="inbox-card__title">Outlook</h2>
            <ol>
              <li>Open Settings, then Mail, then Rules, and add a new rule.</li>
              <li>
                Set the condition to From and use the sender list above, then add the action Forward to and your paisa
                address.
              </li>
            </ol>
            <p>Outlook sends no confirmation mail. Keep the rule to financial senders only.</p>
          </div>
          <p className="inbox-note">
            The same steps are in <code>docs/selfhost/mail-forwarding.md</code>.
          </p>
        </>
      )}
    </div>
  )
}
