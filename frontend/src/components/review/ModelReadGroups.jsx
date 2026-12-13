import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'

function groupName(group) {
  if (group.kind === 'sms') return `${group.label} messages`
  if (group.kind === 'mail') return `Mail from ${group.label}`
  return group.label
}

// What approving counts for trust, per group kind. A group of imported mail, or one that is only a guess from the
// account, never makes a sender trusted.
function trustNote(group, groups) {
  if (group === null) {
    return groups.some((g) => g.counts_for_trust)
      ? 'Approving them all at once counts at most one approval per sender towards trusting that sender. Trust comes from approving messages one by one.'
      : "This doesn't count toward trusting anyone."
  }
  return group.counts_for_trust
    ? 'This counts as one approval for this sender, however many it holds. Trust comes from approving messages one by one.'
    : "This doesn't count toward trusting anyone: these messages have no sender that paisa can verify."
}

function reads(n) {
  return `${n} ${n === 1 ? 'read' : 'reads'}`
}

function Sample({ tx }) {
  const category = tx.components?.[0]?.category_name
  return (
    <li className="model-group__sample">
      <span className="model-group__merchant">{tx.description}</span>
      <span className="model-group__amount">{formatMoney(tx.total_amount, tx.currency)}</span>
      <span className="model-group__meta">
        {[formatDate(tx.date), tx.account_name, category].filter(Boolean).join(' · ')}
      </span>
    </li>
  )
}

// Phase 22.18: the senders of the items that wait for an account, with one button to book them all to one account.
// The owner confirms the account, so the server treats these messages as that sender's.
function WaitingGroups({ waiting, onAssign }) {
  if (!waiting || waiting.length === 0) return null
  return (
    <section className="model-groups model-groups--waiting" aria-label="Waiting for an account, by sender">
      <h2 className="model-groups__title">Waiting for an account</h2>
      <ul className="model-groups__list">
        {waiting.map((group) => (
          <li key={group.key} className="model-group glass">
            <div className="model-group__head">
              <span className="model-group__name">
                {groupName(group)} · {reads(group.count)}
              </span>
            </div>
            <div className="model-group__actions">
              <button
                type="button"
                className="btn btn-primary"
                aria-label={`Assign all ${group.count} from ${groupName(group)} to an account`}
                onClick={() => onAssign(group)}
              >
                Assign all to account…
              </button>
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}

// Phase 22.7: the plain model reads of Review, grouped by who sent the message. One group is approved with its own
// ids (the server refuses if they moved). "Show all" lists just that group's cards below. Imported mail never makes
// a sender trusted, and a group counts once per sender whatever its size.
export default function ModelReadGroups({ groups, shown, onShow, onApprove, everyCard, onEveryCard, waiting = [], onAssign }) {
  const [confirm, setConfirm] = useState(null) // the group (or 'all') being confirmed
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if ((!groups || groups.length === 0) && waiting.length === 0) return null
  if (!groups || groups.length === 0) return <WaitingGroups waiting={waiting} onAssign={onAssign} />
  const total = groups.reduce((n, g) => n + g.count, 0)
  const target = confirm === 'all' ? null : confirm
  const count = confirm === 'all' ? total : confirm?.count

  async function approve() {
    setBusy(true)
    setError('')
    try {
      await onApprove(target)
      setConfirm(null)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not approve these.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="model-groups" aria-label="Model reads by sender">
      <div className="model-groups__head">
        <h2 className="model-groups__title">Read by the model ({total})</h2>
        {groups.length > 1 && (
          <button type="button" className="btn btn-secondary" onClick={() => setConfirm('all')}>
            Approve all {total}
          </button>
        )}
      </div>
      <p className="settings-hint">
        Every field was found. Group them by sender and approve the senders you know. Anything with a possible
        duplicate, transfer, deposit or doubt stays below.
      </p>
      <button
        type="button"
        className="link-btn model-groups__every"
        aria-pressed={everyCard}
        onClick={() => onEveryCard(!everyCard)}
      >
        {everyCard ? 'Hide the individual cards' : `Show every card (${total})`}
      </button>
      <ul className="model-groups__list">
        {groups.map((group) => {
          const active = shown === group.key
          return (
            <li key={group.key} className="model-group glass">
              <div className="model-group__head">
                <span className="model-group__name">
                  {groupName(group)} · {reads(group.count)}
                </span>
              </div>
              <ul className="model-group__samples" aria-label={`Newest from ${groupName(group)}`}>
                {group.samples.map((tx) => (
                  <Sample key={tx.id} tx={tx} />
                ))}
              </ul>
              <div className="model-group__actions">
                <button
                  type="button"
                  className="btn btn-primary"
                  aria-label={`Approve these ${group.count} from ${groupName(group)}`}
                  onClick={() => setConfirm(group)}
                >
                  Approve these {group.count}
                </button>
                <button
                  type="button"
                  className="btn btn-secondary"
                  aria-pressed={active}
                  onClick={() => onShow(active ? null : group.key)}
                >
                  {active ? 'Show everything' : 'Show all'}
                </button>
              </div>
            </li>
          )
        })}
      </ul>
      <WaitingGroups waiting={waiting} onAssign={onAssign} />
      {confirm && (
        <Modal title={target ? `Approve ${count} from ${groupName(target)}?` : 'Approve all model reads?'} onClose={() => !busy && setConfirm(null)}>
          <p>
            Approve {count} {count === 1 ? 'transaction' : 'transactions'} the model read from {target ? groupName(target) : 'your messages'}?
            They will count towards your balance and spending.
          </p>
          <p className="settings-hint">
            {trustNote(target, groups)}
          </p>
          {error && <div className="form-error">{error}</div>}
          <div className="modal__actions">
            <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setConfirm(null)}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" disabled={busy} onClick={approve}>
              {busy ? 'Approving…' : `Approve ${count}`}
            </button>
          </div>
        </Modal>
      )}
    </section>
  )
}
