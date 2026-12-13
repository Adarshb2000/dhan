import { useEffect, useState } from 'react'
import { addSenderAddress, listSenders, removeSender } from '../../api/accounts.js'
import { useToast } from '../../context/ToastContext.jsx'

// The accounts a sender's mail can be tied to (the server refuses any other kind).
export const SENDER_TYPES = ['wallet', 'bank', 'credit_card']

// "Mail senders" (Phase 22.21): mail from a linked address that names no card or account number goes to this account. The
// owner types the address; paisa keeps only a keyed hash of it and the domain as the label. Adding one books the mail that
// already waits for that sender (live mail only when its signature checks out; imported mail by its From address).
export default function SendersPanel({ account, onChanged }) {
  const toast = useToast()
  const [senders, setSenders] = useState(null)
  const [address, setAddress] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    listSenders(account.id).then(setSenders, () => setSenders([]))
  }, [account.id])

  if (!SENDER_TYPES.includes(account.type)) return null

  async function add(event) {
    event.preventDefault()
    if (!address.trim()) return
    setBusy(true)
    setError('')
    try {
      const made = await addSenderAddress(account.id, address.trim())
      setSenders(await listSenders(account.id))
      setAddress('')
      toast.success(
        made.booked > 0
          ? `Linked ${made.label}. ${made.booked} waiting ${made.booked === 1 ? 'item' : 'items'} booked.`
          : `Linked ${made.label}`,
      )
      if (made.booked > 0) onChanged?.()
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not add that sender.')
    } finally {
      setBusy(false)
    }
  }

  async function remove(link) {
    setError('')
    try {
      await removeSender(account.id, link.id)
      setSenders((list) => list.filter((s) => s.id !== link.id))
    } catch {
      setError('Could not remove that sender.')
    }
  }

  return (
    <section className="account-senders glass" aria-labelledby="account-senders-title">
      <h2 className="section-title" id="account-senders-title">
        Mail senders
      </h2>
      {senders && senders.length > 0 ? (
        <div className="chip-list" id="account-senders" role="group" aria-labelledby="account-senders-title">
          {senders.map((s) => (
            <span className="chip" key={s.id}>
              {s.kind === 'mail' ? 'Mail' : 'Text'} · {s.label}
              <button type="button" className="chip__remove" aria-label={`Remove sender ${s.label}`} onClick={() => remove(s)}>
                ×
              </button>
            </span>
          ))}
        </div>
      ) : (
        <p className="form-hint" id="account-senders">
          No linked senders.
        </p>
      )}
      <p className="form-hint">
        Mail from a linked address that names no card or account number goes to this account. Live mail counts only when its
        sender signature checks out; mail you imported counts by its From address.
      </p>
      <form className="account-senders__add" onSubmit={add}>
        <label htmlFor="account-sender-address">Add a sender</label>
        <div className="account-senders__row">
          <input
            id="account-sender-address"
            type="email"
            inputMode="email"
            autoComplete="off"
            placeholder="no-reply@example.com"
            value={address}
            onChange={(e) => setAddress(e.target.value)}
            disabled={busy}
          />
          <button type="submit" className="btn btn-secondary" disabled={busy || !address.trim()}>
            {busy ? 'Adding…' : 'Add sender'}
          </button>
        </div>
      </form>
      {error && (
        <div className="form-error" role="alert">
          {error}
        </div>
      )}
    </section>
  )
}
