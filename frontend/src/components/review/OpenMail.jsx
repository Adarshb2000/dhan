import { useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import MailKeyGate from '../mail/MailKeyGate.jsx'
import MailMessageView from '../mail/MailMessageView.jsx'
import Modal from '../ui/Modal.jsx'

// "Open the mail" over Review instead of leaving it: a dialog with the mail key gate (the browser remembers the key
// for the tab, so it asks once), the message as the Inbox shows it, and a link to the Inbox page. Closing returns
// focus to this button and leaves Review where it was scrolled. hint: show the password hints of the mail.
export default function OpenMail({ messageId, label = 'Open the mail', ariaLabel, hint = false, className = 'link-btn' }) {
  const [open, setOpen] = useState(false)
  const button = useRef(null)

  function close() {
    setOpen(false)
    // Modal puts focus back on the element that was focused when it opened; this makes it sure on every browser.
    requestAnimationFrame(() => button.current?.focus({ preventScroll: true }))
  }

  return (
    <>
      <button
        ref={button}
        type="button"
        className={className}
        aria-label={ariaLabel}
        aria-haspopup="dialog"
        onClick={() => setOpen(true)}
      >
        {label}
      </button>
      {open && (
        <Modal title="Mail" size="large" onClose={close}>
          <MailKeyGate>
            {(mailKey) => (
              <>
                <MailMessageView id={messageId} mailKey={mailKey} hint={hint} onBack={close} />
                <Link className="link-btn review-mail__inbox" to={`/inbox/${messageId}${hint ? '?hint=password' : '?from=review'}`}>
                  Open in Inbox
                </Link>
              </>
            )}
          </MailKeyGate>
        </Modal>
      )}
    </>
  )
}
