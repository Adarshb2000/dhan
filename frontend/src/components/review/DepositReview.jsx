import { useState } from 'react'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'

// The Review card of a fixed deposit (Phase 19.2). One of three questions, never a guess:
//  check    - the advice failed a check (the words disagree with the digits, a value was not read...): fix the
//             amounts and add the deposit, or say it is not a fixed deposit. Nothing is booked until then.
//  funding  - the deposit is read and checked, but the bank debit that paid for it is not known: pick that debit, or
//             the account it came from.
//  closure  - a credit looks like this deposit paying out, but does not fit the maturity amount or date.

const FIELDS = [
  ['principal', 'Deposit amount', 'number'],
  ['start_date', 'Start date', 'date'],
  ['maturity_date', 'Maturity date', 'date'],
  ['maturity_amount', 'Maturity amount', 'number'],
  ['rate', 'Interest rate (% a year)', 'number'],
  ['period_text', 'Period', 'text'],
  ['number_last4', 'Deposit number, last 4 digits', 'text'],
  ['bank_name', 'Bank', 'text'],
  ['maturity_instruction', 'At maturity', 'text'],
]

function CheckForm({ item, run, busy }) {
  const deposit = item.deposit
  const [values, setValues] = useState(() =>
    Object.fromEntries(FIELDS.map(([key]) => [key, deposit.fields[key] === null || deposit.fields[key] === undefined ? '' : String(deposit.fields[key])])),
  )
  const [payout, setPayout] = useState(Boolean(deposit.fields.interest_payout))
  const missing = ['principal', 'start_date', 'maturity_date', 'maturity_amount', 'rate'].some((k) => !values[k])

  function submit() {
    const body = {}
    for (const [key] of FIELDS) {
      if (values[key] !== '') body[key] = values[key]
    }
    body.interest_payout = payout
    return run((api) => api.depositConfirm(item.id, body), { haptic: true, message: 'Fixed deposit added' })
  }

  return (
    <div className="review-card__create">
      {FIELDS.map(([key, label, type]) => (
        <div className="form-field" key={key}>
          <label htmlFor={`fd-${item.id}-${key}`}>{label}</label>
          <input
            id={`fd-${item.id}-${key}`}
            type={type}
            step={type === 'number' ? '0.01' : undefined}
            inputMode={key === 'number_last4' ? 'numeric' : undefined}
            maxLength={key === 'number_last4' ? 4 : undefined}
            value={values[key]}
            onChange={(e) => setValues((v) => ({ ...v, [key]: e.target.value }))}
          />
        </div>
      ))}
      <label className="review-card__check" htmlFor={`fd-${item.id}-payout`}>
        <input id={`fd-${item.id}-payout`} type="checkbox" checked={payout} onChange={(e) => setPayout(e.target.checked)} /> The interest is
        paid out during the term (the maturity amount can then equal the deposit amount)
      </label>
      <div className="review-card__actions">
        <button type="button" className="btn btn-primary" disabled={busy || missing} onClick={submit}>
          Add the deposit
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          disabled={busy}
          onClick={() => run((api) => api.depositDismiss(item.id), { optimistic: true, message: 'Dismissed. Nothing was booked.' })}
        >
          Not a fixed deposit
        </button>
      </div>
    </div>
  )
}

function Candidate({ c, selected, onSelect, name }) {
  return (
    <label className="review-card__target">
      <input type="radio" name={name} checked={selected} onChange={onSelect} />{' '}
      <strong>{c.description}</strong>
      <span>
        {formatMoney(c.amount, c.currency)} · {formatDate(c.date)} · {c.account_name || 'No account'}
        {c.status === 'pending_review' ? ' · waiting for review' : ''}
      </span>
    </label>
  )
}

function FundingForm({ item, run, busy }) {
  const deposit = item.deposit
  const [txId, setTxId] = useState(deposit.candidates.length === 1 ? deposit.candidates[0].transaction_id : '')
  const [accountId, setAccountId] = useState(deposit.suggested_source_id || '')
  const name = `fd-pick-${item.id}`

  return (
    <div className="review-card__create">
      {deposit.candidates.length > 0 && (
        <>
          <strong>A debit already in Paisa</strong>
          {deposit.candidates.map((c) => (
            <Candidate key={c.transaction_id} c={c} name={name} selected={txId === c.transaction_id} onSelect={() => { setTxId(c.transaction_id); setAccountId('') }} />
          ))}
          <div className="review-card__actions">
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy || !txId}
              onClick={() => run((api) => api.depositFund(item.id, { transaction_id: txId }), { haptic: true, message: 'The debit now pays into the deposit. Undo it from the transaction.' })}
            >
              This debit paid for it
            </button>
          </div>
        </>
      )}
      <div className="form-field">
        <label htmlFor={`fd-acct-${item.id}`}>{deposit.candidates.length > 0 ? 'Or no debit is in Paisa: paid from' : 'Paid from'}</label>
        <select id={`fd-acct-${item.id}`} value={accountId} onChange={(e) => { setAccountId(e.target.value); setTxId('') }}>
          <option value="">Choose an account</option>
          {deposit.sources.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name}
            </option>
          ))}
        </select>
      </div>
      <div className="review-card__actions">
        <button
          type="button"
          className="btn btn-primary"
          disabled={busy || !accountId}
          onClick={() => run((api) => api.depositFund(item.id, { account_id: accountId }), { haptic: true, message: 'Transfer added. Undo it from the transaction.' })}
        >
          Paid from this account
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          disabled={busy}
          onClick={() => run((api) => api.depositDismiss(item.id), { optimistic: true, message: 'Deposit removed. Nothing was booked.' })}
        >
          Remove this deposit
        </button>
      </div>
    </div>
  )
}

function ClosureForm({ item, run, busy }) {
  const c = item.deposit.closure
  return (
    <div className="review-card__create">
      <Candidate c={c} name={`fd-close-${item.id}`} selected onSelect={() => {}} />
      <div className="review-card__actions">
        <button
          type="button"
          className="btn btn-primary"
          disabled={busy}
          onClick={() => run((api) => api.depositClosure(item.id, true), { haptic: true, message: 'Booked as the deposit paying out. Undo it from the transaction.' })}
        >
          Yes, the deposit paid out
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          disabled={busy}
          onClick={() => run((api) => api.depositClosure(item.id, false), { optimistic: true, message: 'Left as it was' })}
        >
          No, it is something else
        </button>
      </div>
    </div>
  )
}

function RenewalForm({ item, run, busy }) {
  const { renewal_target: target, renewal_choices: choices } = item.deposit
  const [pick, setPick] = useState(target ? target.id : '')
  const f = item.deposit.fields
  return (
    <div className="review-card__create">
      <div className="review-card__target">
        <strong>The advice says</strong>
        <span>
          {target
            ? `${formatMoney(f.principal, item.currency || 'INR')} renewed until ${f.maturity_date ? formatDate(f.maturity_date) : '?'} for ${f.maturity_amount ? formatMoney(f.maturity_amount, item.currency || 'INR') : '?'} at ${Number(f.rate)}%`
            : `${formatMoney(f.principal, item.currency || 'INR')} from ${f.start_date ? formatDate(f.start_date) : '?'} to ${f.maturity_date ? formatDate(f.maturity_date) : '?'}, maturing at ${f.maturity_amount ? formatMoney(f.maturity_amount, item.currency || 'INR') : '?'} at ${Number(f.rate)}%`}
        </span>
      </div>
      {target ? (
        <div className="review-card__target">
          <strong>Renews {target.name}</strong>
          <span>
            Now matures {target.maturity_date ? formatDate(target.maturity_date) : '?'} for{' '}
            {target.maturity_amount ? formatMoney(target.maturity_amount, item.currency || 'INR') : '?'}
          </span>
        </div>
      ) : (
        <div className="form-field">
          <label htmlFor={`fd-renews-${item.id}`}>Which deposit does it renew?</label>
          <select id={`fd-renews-${item.id}`} value={pick} onChange={(e) => setPick(e.target.value)}>
            <option value="">Choose a deposit</option>
            {choices.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
        </div>
      )}
      <div className="review-card__actions">
        <button
          type="button"
          className="btn btn-primary"
          disabled={busy || !pick}
          onClick={() => run((api) => api.depositApplyRenewal(item.id, target ? null : pick), { haptic: true, message: 'Renewed. Undo it from the deposit.' })}
        >
          Yes, it was renewed
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          disabled={busy}
          onClick={() => run((api) => api.depositDismiss(item.id), { optimistic: true, message: 'Added as a new deposit.' })}
        >
          It&apos;s a new deposit
        </button>
      </div>
      {!target && <p className="review-card__notice">A new deposit account is made from this advice, and the debit that paid for it is looked for.</p>}
    </div>
  )
}

export default function DepositReview({ item, run, busy }) {
  const deposit = item.deposit
  const heading = { check: 'Fixed deposit advice, check the amounts', funding: 'Fixed deposit: what paid for it?', closure: 'Is this the deposit paying out?', renewal: 'Fixed deposit renewal' }[deposit.state]
  return (
    <>
      <div className="review-card__notice">{heading}</div>
      {deposit.reason && <div className="review-card__notice">{deposit.reason}</div>}
      {deposit.state === 'check' && <CheckForm item={item} run={run} busy={busy} />}
      {deposit.state === 'funding' && <FundingForm item={item} run={run} busy={busy} />}
      {deposit.state === 'renewal' && <RenewalForm item={item} run={run} busy={busy} />}
      {deposit.state === 'closure' && deposit.closure && <ClosureForm item={item} run={run} busy={busy} />}
    </>
  )
}
