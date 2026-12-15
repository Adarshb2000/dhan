import { useState } from 'react'
import { assignTradeAccount, undoTrade } from '../../api/investments.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'

const SOURCE_LABEL = {
  kite_csv: 'Kite holdings file',
  zerodha_xlsx: 'Console holdings export',
  groww_xlsx: 'Groww holdings export',
  generic_csv: 'holdings file',
  generic_xlsx: 'holdings file',
  email_statement: 'email statement',
  email_cas: 'email CAS',
}

const HELD_ACTION = {
  oversold: 'Upload a holdings file or CAS to fix this.',
  unknown_security: 'Upload a holdings file or CAS to add this security, or dismiss it.',
}

function snapshotLabel(snapshot) {
  const source = SOURCE_LABEL[snapshot.source] || 'holdings snapshot'
  return `Last snapshot: ${source} as of ${formatDate(snapshot.as_of)}`
}

function TradeLine({ trade, children }) {
  return (
    <div className="trade">
      <span className="trade__what">
        <span className={`trade__side trade__side--${trade.side}`}>{trade.side === 'buy' ? 'Bought' : 'Sold'}</span>{' '}
        {Number(trade.quantity)} {trade.symbol}
      </span>
      <span className="trade__meta">
        {formatDate(trade.trade_date)} · at {formatMoney(trade.price, 'INR')}
      </span>
      {children}
    </div>
  )
}

// One account's contract-note trades: those applied since the last snapshot (undo by note) and the held ones.
export function AccountTrades({ account, onChanged }) {
  const toast = useToast()
  const [busy, setBusy] = useState(null)
  const { last_snapshot: snapshot, trades = [], held_trades: held = [] } = account

  async function act(trade, label) {
    setBusy(trade.id)
    try {
      await undoTrade(trade.id)
      toast.success(label)
      await onChanged()
    } catch (err) {
      toast.fromError(err, 'Could not undo that.')
    } finally {
      setBusy(null)
    }
  }

  // Undo works on a whole contract note, so the button sits on the first trade of each note.
  const firstOfNote = new Set()
  const notes = new Set()
  for (const t of trades) {
    if (!notes.has(t.contract_note_no)) {
      notes.add(t.contract_note_no)
      firstOfNote.add(t.id)
    }
  }

  if (!snapshot && trades.length === 0 && held.length === 0) return null
  return (
    <div className="trades" aria-label={`Trades for ${account.account_name}`}>
      {snapshot && <p className="portfolio-snapshot">{snapshotLabel(snapshot)}</p>}
      {trades.length > 0 && (
        <>
          <h3 className="trades__title">Trades since the last snapshot</h3>
          <div className="card card--flush">
            {trades.map((t) => (
              <TradeLine key={t.id} trade={t}>
                {firstOfNote.has(t.id) && (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm trade__action"
                    disabled={busy === t.id}
                    onClick={() => act(t, 'Contract note undone')}
                  >
                    {busy === t.id ? 'Undoing…' : 'Undo this note'}
                  </button>
                )}
              </TradeLine>
            ))}
          </div>
        </>
      )}
      {held.length > 0 && (
        <>
          <h3 className="trades__title">Trades not applied</h3>
          <div className="card card--flush">
            {held.map((t) => (
              <TradeLine key={t.id} trade={t}>
                <span className="trade__why">
                  {t.reason_text}. {HELD_ACTION[t.reason] || ''}
                </span>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm trade__action"
                  disabled={busy === t.id}
                  onClick={() => act(t, 'Trade dismissed')}
                >
                  Dismiss
                </button>
              </TradeLine>
            ))}
          </div>
        </>
      )}
    </div>
  )
}

// Held for want of an account: pick the brokerage account and the whole note is booked.
export function UnassignedTrades({ trades, accounts, onChanged }) {
  const toast = useToast()
  const [choice, setChoice] = useState({})
  const [busy, setBusy] = useState(null)
  if (!trades || trades.length === 0) return null

  async function assign(trade) {
    const accountId = choice[trade.contract_note_no]
    if (!accountId) return
    setBusy(trade.id)
    try {
      await assignTradeAccount(trade.id, accountId)
      toast.success('Contract note applied')
      await onChanged()
    } catch (err) {
      toast.fromError(err, 'Could not apply that note.')
    } finally {
      setBusy(null)
    }
  }

  const seen = new Set()
  return (
    <section aria-label="Trades waiting for an account">
      <div className="section-head">
        <h2 className="section-head__title">Trades waiting for an account</h2>
      </div>
      <div className="card card--flush">
        {trades.map((t) => {
          const first = !seen.has(t.contract_note_no)
          seen.add(t.contract_note_no)
          return (
            <TradeLine key={t.id} trade={t}>
              {first && (
                <span className="trade__pick">
                  <select
                    aria-label="Brokerage account"
                    value={choice[t.contract_note_no] || ''}
                    onChange={(e) => setChoice({ ...choice, [t.contract_note_no]: e.target.value })}
                  >
                    <option value="">Which account?</option>
                    {accounts.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.name}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    disabled={!choice[t.contract_note_no] || busy === t.id}
                    onClick={() => assign(t)}
                  >
                    Apply note
                  </button>
                </span>
              )}
            </TradeLine>
          )
        })}
      </div>
    </section>
  )
}
