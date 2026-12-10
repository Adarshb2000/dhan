import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import Skeleton from '../ui/Skeleton.jsx'
import { listSplits, settleSplit } from '../../api/splits.js'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import { haptic } from '../../utils/haptics.js'
import './Splits.css'

const TYPE_LABELS = { owed_to_me: 'owes you', i_owe: 'you owe' }

function netClass(net) {
  const n = Number(net)
  return n > 0 ? 'person-card__net--pos' : n < 0 ? 'person-card__net--neg' : ''
}

export default function PersonSummary({ person, defaultCurrency, accounts, onChanged }) {
  const [open, setOpen] = useState(false)
  const [splits, setSplits] = useState(null)
  const [error, setError] = useState('')
  const [settling, setSettling] = useState(null) // split being settled
  const [accountId, setAccountId] = useState('')
  const [busy, setBusy] = useState(false)
  const [settleError, setSettleError] = useState('')

  // The Splits account lives in the default currency, so the settlement
  // account must too (backend rejects anything else with 422).
  const eligible = accounts.filter((a) => a.type !== 'splits' && a.currency === defaultCurrency)

  async function loadSplits() {
    setError('')
    try {
      setSplits(await listSplits({ personName: person.person_name }))
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load splits.')
    }
  }

  function toggle() {
    const next = !open
    setOpen(next)
    if (next) loadSplits()
  }

  function startSettle(split) {
    setSettling(split)
    setAccountId(eligible[0]?.id || '')
    setSettleError('')
  }

  async function confirmSettle() {
    setBusy(true)
    setSettleError('')
    try {
      await settleSplit(settling.id, { account_id: accountId })
      haptic([10, 30, 10])
      setSettling(null)
      await loadSplits()
      await onChanged?.()
    } catch (err) {
      setSettleError(err.response?.data?.detail || 'Could not settle split.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="person-card glass animate-fade-in">
      <button type="button" className="person-card__head" onClick={toggle} aria-expanded={open}>
        <span className="person-card__name">{person.person_name}</span>
        <span className="person-card__count">{person.split_count} open</span>
        <span className={`amount person-card__net ${netClass(person.net)}`}>
          {Number(person.net) > 0 ? '+' : ''}
          {formatMoney(person.net, defaultCurrency)}
        </span>
      </button>

      {open && (
        <div className="person-card__splits">
          {error && <div className="form-error">{error}</div>}
          {!splits && !error && <Skeleton count={2} height={48} />}
          {splits &&
            splits.map((split) => (
              <div
                key={split.id}
                className={`person-split${split.is_settled ? ' person-split--settled' : ''}`}
              >
                <div className="person-split__body">
                  <div className="person-split__desc">{split.transaction_description}</div>
                  <div className="person-split__meta">
                    {formatDate(split.transaction_date)} · {TYPE_LABELS[split.type]}{' '}
                    {formatMoney(split.amount, split.currency)}
                    {split.is_settled && ` · settled ${formatDate(split.settled_date)}`}
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-secondary person-split__settle"
                  disabled={split.is_settled}
                  onClick={() => startSettle(split)}
                >
                  {split.is_settled ? 'Settled' : 'Settle'}
                </button>
              </div>
            ))}
        </div>
      )}

      {settling && (
        <Modal title={`Settle with ${person.person_name}`} onClose={() => setSettling(null)}>
          <div className="settle-picker">
            <p className="muted">
              {formatMoney(settling.amount, settling.currency)} {TYPE_LABELS[settling.type]}. Choose the
              account the money {settling.type === 'owed_to_me' ? 'lands in' : 'leaves from'}.
            </p>
            {eligible.length === 0 ? (
              <div className="form-error">No {defaultCurrency} account available to settle into.</div>
            ) : (
              <div className="form-field">
                <label htmlFor="settle-account">Account</label>
                <select id="settle-account" value={accountId} onChange={(e) => setAccountId(e.target.value)}>
                  {eligible.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
              </div>
            )}
            {settleError && <div className="form-error">{settleError}</div>}
          </div>
          <div className="modal__actions">
            <button type="button" className="btn btn-secondary" onClick={() => setSettling(null)}>
              Cancel
            </button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={confirmSettle}
              disabled={busy || !accountId}
            >
              {busy ? 'Settling…' : 'Settle'}
            </button>
          </div>
        </Modal>
      )}
    </div>
  )
}
