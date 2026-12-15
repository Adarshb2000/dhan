import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { findPaymentForTask } from '../api/ai.js'
import { deleteAllMail, deleteMailMessage, getMailMessage, listMailMessages } from '../api/mail.js'
import MailKeyGate from '../components/mail/MailKeyGate.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { b64decode, openSealed } from '../crypto/mailCrypto.js'
import { safeGmailLink } from '../mail/gmailLink.js'
import { copyText, formatWhen, outcomeLink } from '../mail/format.js'
import '../components/mail/Inbox.css'

const WEEK_MS = 7 * 24 * 60 * 60 * 1000
const decoder = new TextDecoder()

async function openMeta(mailKey, item) {
  try {
    const bytes = await openSealed(mailKey.key, mailKey.publicKey, item.id, 'meta', b64decode(item.meta_sealed))
    return JSON.parse(decoder.decode(bytes))
  } catch {
    return null
  }
}

export default function Inbox() {
  return (
    <div className="page-container page-container--narrow">
      <div className="inbox-header">
        <h1 className="page-title">Inbox</h1>
        <div className="inbox-actions">
          <Link to="/sync#mail" className="btn btn-secondary">
            Import old mail
          </Link>
          <Link to="/inbox/connect" className="btn btn-secondary">
            Connect email
          </Link>
        </div>
      </div>
      <MailKeyGate>{(mailKey) => <InboxList mailKey={mailKey} />}</MailKeyGate>
    </div>
  )
}

function InboxList({ mailKey }) {
  const toast = useToast()
  const [items, setItems] = useState(null)
  const [metas, setMetas] = useState({})
  const [cursor, setCursor] = useState(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [confirmId, setConfirmId] = useState(null)
  const [deleteAllText, setDeleteAllText] = useState('')
  const [showDeleteAll, setShowDeleteAll] = useState(false)
  const [finding, setFinding] = useState(() => new Set())

  const load = useCallback(
    async (after) => {
      const page = await listMailMessages(after)
      const decoded = await Promise.all(
        page.items.map(async (it) => [it.id, it.locked ? null : await openMeta(mailKey, it)]),
      )
      setMetas((m) => ({ ...m, ...Object.fromEntries(decoded) }))
      setItems((prev) => (after && prev ? [...prev, ...page.items] : page.items))
      setCursor(page.next_cursor)
    },
    [mailKey],
  )

  useEffect(() => {
    load(null).catch((err) => {
      toast.fromError(err, 'Could not load messages.')
      setItems([])
    })
  }, [load, toast])

  async function loadMore() {
    setLoadingMore(true)
    try {
      await load(cursor)
    } catch (err) {
      toast.fromError(err, 'Could not load more messages.')
    } finally {
      setLoadingMore(false)
    }
  }

  async function remove(id) {
    try {
      await deleteMailMessage(id)
      setItems((list) => list.filter((m) => m.id !== id))
      setConfirmId(null)
    } catch (err) {
      toast.fromError(err, 'Could not delete the message.')
    }
  }

  async function findPayment(item) {
    if (finding.has(item.id)) return // a second click while the first call runs would only get a 409
    setFinding((ids) => new Set(ids).add(item.id))
    try {
      await findPaymentForTask(item.task_id)
    } catch (err) {
      toast.fromError(err, 'Could not do that.')
      setFinding((ids) => new Set([...ids].filter((i) => i !== item.id)))
      return
    }
    try {
      const fresh = await getMailMessage(item.id)
      setItems((list) => list.map((m) => (m.id === item.id ? fresh : m)))
      toast.success(fresh.summary)
    } catch {
      // filed, but the row could not be refreshed: the next load shows its state
      setItems((list) => list.map((m) => (m.id === item.id ? { ...m, can_find_payment: false } : m)))
      toast.success('Done. Reload the Inbox to see its new state.')
    } finally {
      setFinding((ids) => new Set([...ids].filter((i) => i !== item.id)))
    }
  }

  async function removeAll() {
    try {
      await deleteAllMail()
      setItems([])
      setCursor(null)
      setShowDeleteAll(false)
      setDeleteAllText('')
      toast.success('Inbox emptied')
    } catch (err) {
      toast.fromError(err, 'Could not delete the messages.')
    }
  }

  if (items === null) return <p className="inbox-note">Loading messages...</p>

  const confirmation = items.find((m) => {
    const code = metas[m.id]?.special?.gmail_confirmation
    return m.kind === 'forwarding_confirmation' && code && Date.now() - new Date(m.received_at).getTime() < WEEK_MS
  })

  return (
    <>
      {confirmation && <ConfirmationCard info={metas[confirmation.id].special.gmail_confirmation} />}

      {items.length === 0 ? (
        <div className="glass inbox-card">
          <h2 className="inbox-card__title">No mail yet</h2>
          <p>Forward your bank, card and broker emails to your paisa address and they show up here.</p>
          <Link to="/inbox/connect" className="btn btn-primary">
            Connect email
          </Link>
        </div>
      ) : (
        <ul className="inbox-list">
          {items.map((m) => (
            <MessageRow
              key={m.id}
              item={m}
              meta={metas[m.id]}
              confirming={confirmId === m.id}
              onAskDelete={() => setConfirmId(m.id)}
              onCancel={() => setConfirmId(null)}
              onDelete={() => remove(m.id)}
              onFindPayment={() => findPayment(m)}
              finding={finding.has(m.id)}
            />
          ))}
        </ul>
      )}

      {cursor && (
        <button type="button" className="btn btn-secondary btn-block" onClick={loadMore} disabled={loadingMore}>
          {loadingMore ? 'Loading...' : 'Load more'}
        </button>
      )}

      {items.length > 0 && (
        <div className="inbox-danger">
          {showDeleteAll ? (
            <div className="glass inbox-card">
              <p>This deletes every message in your inbox for good. Type delete all to confirm.</p>
              <div className="inbox-inline">
                <input
                  value={deleteAllText}
                  onChange={(e) => setDeleteAllText(e.target.value)}
                  aria-label="Type delete all to confirm"
                  placeholder="delete all"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={deleteAllText.trim().toLowerCase() !== 'delete all'}
                  onClick={removeAll}
                >
                  Delete
                </button>
              </div>
              <button type="button" className="inbox-link-btn" onClick={() => setShowDeleteAll(false)}>
                Cancel
              </button>
            </div>
          ) : (
            <button type="button" className="inbox-link-btn inbox-link-btn--negative" onClick={() => setShowDeleteAll(true)}>
              Delete all messages
            </button>
          )}
        </div>
      )}
    </>
  )
}

function ConfirmationCard({ info }) {
  const toast = useToast()
  const link = safeGmailLink(info.link)
  async function copy() {
    if (await copyText(info.code)) toast.success('Code copied')
    else toast.error('Could not copy. Select the code and copy it by hand.')
  }
  return (
    <div className="glass inbox-card inbox-card--highlight">
      <h2 className="inbox-card__title">Gmail forwarding confirmation</h2>
      {info.code && <div className="inbox-code">{info.code}</div>}
      <div className="inbox-actions">
        {info.code && (
          <button type="button" className="btn btn-primary" onClick={copy}>
            Copy code
          </button>
        )}
        {link && (
          <a className="btn btn-secondary" href={link} target="_blank" rel="noopener noreferrer">
            Open confirmation link
          </a>
        )}
      </div>
      <p>Gmail sent this to confirm that you own this inbox. Open the link or enter the code in Gmail to start forwarding.</p>
      <p>Only use this if you just added this address in Gmail.</p>
    </div>
  )
}

function MessageRow({ item, meta, confirming, onAskDelete, onCancel, onDelete, onFindPayment, finding }) {
  const link = outcomeLink(item.outcome)
  return (
    <li className="glass inbox-row">
      {item.locked ? (
        <p className="inbox-row__locked">Locked: your password was reset, so this message can no longer be opened.</p>
      ) : (
        <>
          <span className="inbox-row__from">{meta?.from || 'Unknown sender'}</span>
          <Link to={`/inbox/${item.id}`} className="inbox-row__subject">
            {meta ? meta.subject || '(no subject)' : 'This message could not be opened with the stored key.'}
          </Link>
        </>
      )}
      <span className="inbox-row__meta">
        {formatWhen(item.received_at)}
        {item.source === 'import' && <span className="inbox-chip inbox-chip--import"> Imported</span>}
      </span>
      <div className="inbox-row__foot">
        {link ? (
          <Link to={link} className="inbox-chip">
            {item.summary}
          </Link>
        ) : (
          <span className="inbox-chip">{item.summary}</span>
        )}
        {item.can_find_payment && (
          <button type="button" className="inbox-link-btn" disabled={finding} onClick={onFindPayment}>
            Find its payment
          </button>
        )}
        {confirming ? (
          <span className="inbox-actions">
            <button type="button" className="inbox-link-btn inbox-link-btn--negative" onClick={onDelete}>
              Confirm delete
            </button>
            <button type="button" className="inbox-link-btn" onClick={onCancel}>
              Cancel
            </button>
          </span>
        ) : (
          <button type="button" className="inbox-link-btn" onClick={onAskDelete}>
            Delete
          </button>
        )}
      </div>
    </li>
  )
}
