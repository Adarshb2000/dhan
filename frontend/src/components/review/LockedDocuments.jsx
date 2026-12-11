import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { discardDocument, listLockedDocuments, unlockDocument } from '../../api/documents.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'
import '../investments/Portfolio.css'

function errorText(err, fallback) {
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

function metaLine(item) {
  const what = item.kind === 'receipt' ? 'Receipt' : item.kind === 'statement_import' ? 'Bank statement' : 'Statement'
  const from = item.source === 'mail' ? (item.sender_domain ? `Mail from ${item.sender_domain}` : 'Mail') : 'Upload'
  return `${what} · ${from} · ${formatDate(item.received_at)}`
}

function LockedRow({ item, onDone }) {
  const toast = useToast()
  const navigate = useNavigate()
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirming, setConfirming] = useState(false)
  const timer = useRef(null)
  const field = `locked-${item.kind}-${item.id}`

  async function submit(e) {
    e.preventDefault()
    setBusy(true)
    setError('')
    try {
      const res = await unlockDocument(item.kind, item.id, { password, remember })
      setPassword('')
      const base = item.kind === 'receipt' ? 'Unlocked, processing' : 'Unlocked'
      const n = res.also_unlocked
      toast.success(n > 0 ? `${base}, also opened ${n} other ${n === 1 ? 'document' : 'documents'}` : base)
      onDone()
      if (item.kind === 'statement_import') navigate(`/upload/statement/${item.id}`)
    } catch (err) {
      setError(errorText(err, 'Could not unlock this document.'))
      setBusy(false)
    }
  }

  useEffect(() => () => clearTimeout(timer.current), [])

  async function discard() {
    if (!confirming) {
      setConfirming(true)
      timer.current = setTimeout(() => setConfirming(false), 4000)
      return
    }
    clearTimeout(timer.current)
    setConfirming(false)
    setBusy(true)
    setError('')
    try {
      await discardDocument(item.kind, item.id)
      toast.success('Discarded')
      onDone()
    } catch (err) {
      setError(errorText(err, 'Could not discard this document.'))
      setBusy(false)
    }
  }

  return (
    <form className="statement glass" onSubmit={submit} autoComplete="off">
      <span className="statement__title">{item.title}</span>
      <span className="statement__meta">{metaLine(item)}</span>
      {item.inbox_message_id ? (
        <Link
          className="link-btn statement__mail"
          to={`/inbox/${item.inbox_message_id}?hint=password`}
          aria-label={`Open the mail for ${item.title}`}
        >
          Open the mail
        </Link>
      ) : (
        item.source === 'mail' && <span className="statement__meta">The mail is no longer in Inbox</span>
      )}
      {error && <div className="form-error" role="alert">{error}</div>}
      <label htmlFor={field}>PDF password (often your PAN in capitals)</label>
      <input
        id={field}
        type="password"
        autoComplete="new-password"
        spellCheck={false}
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        required
      />
      <label className="statement__remember">
        <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} /> Remember this
        password
      </label>
      <button type="submit" className="btn btn-primary" disabled={busy || !password}>
        {busy ? 'Working…' : 'Unlock'}
      </button>
      <button type="button" className="btn btn-secondary" disabled={busy} onClick={discard}>
        {confirming ? 'Delete file?' : 'Discard'}
      </button>
    </form>
  )
}

// Every PDF that waits for a password, in one place. Hidden when nothing waits.
export default function LockedDocuments({ onChanged, reloadKey = 0 }) {
  const [items, setItems] = useState([])

  const load = useCallback(async () => {
    try {
      setItems(await listLockedDocuments())
    } catch {
      /* the rest of the page still works */
    }
  }, [])

  useEffect(() => {
    load()
  }, [load, reloadKey])

  const done = useCallback(() => {
    load()
    onChanged?.()
  }, [load, onChanged])

  if (items.length === 0) return null
  return (
    <section aria-label="Needs a password">
      <div className="section-head">
        <h2 className="section-head__title">Needs a password</h2>
      </div>
      <div className="statements">
        {items.map((item) => (
          <LockedRow key={`${item.kind}:${item.id}`} item={item} onDone={done} />
        ))}
      </div>
    </section>
  )
}
