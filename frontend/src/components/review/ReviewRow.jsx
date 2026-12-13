import { useEffect, useState } from 'react'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import { Confidence } from './ReviewCard.jsx'

// Kinds whose own card has a Dismiss or Discard button, so a bulk dismiss may take them.
export const BULK_KINDS = ['transaction', 'potential_match', 'unlinked']

const KIND_LABEL = {
  transaction: 'New',
  potential_match: 'Possible match',
  unlinked: 'Needs account',
  possible_duplicate: 'Duplicate',
  possible_transfer: 'Transfer',
  fixed_deposit: 'Fixed deposit',
}

export function isBulkItem(item) {
  return BULK_KINDS.includes(item.kind)
}

// A tick box for one card: shown in both views. Cards without a Dismiss button of their own have none.
export function SelectBox({ item, selected, onToggle }) {
  if (!isBulkItem(item)) return <span className="review-select review-select--none" aria-hidden="true" />
  const name = item.description || 'this item'
  return (
    <label className="review-select">
      <input type="checkbox" checked={selected} onChange={() => onToggle(item)} aria-label={`Select ${name}`} />
    </label>
  )
}

// One compact row of the list view. The expand button opens the ordinary review card (``children``) in place,
// so every action is the card's own. Once opened the card stays mounted, hidden when closed, so an edit in
// progress is not lost by closing the row.
export default function ReviewRow({ item, currency, selected, onToggle, reveal = false, children }) {
  const [open, setOpen] = useState(false)
  const [everOpened, setEverOpened] = useState(false)
  const bodyId = `review-row-${item.kind}-${item.id}`
  const name = item.description || 'No description'

  // A link to this very item opens its row.
  useEffect(() => {
    if (reveal) {
      setEverOpened(true)
      setOpen(true)
    }
  }, [reveal])

  function toggle() {
    setEverOpened(true)
    setOpen((v) => !v)
  }

  return (
    <div className={`review-row glass${open ? ' review-row--open' : ''}`} data-review-key={`${item.kind}:${item.id}`} tabIndex={-1}>
      <div className="review-row__line">
        <SelectBox item={item} selected={selected} onToggle={onToggle} />
        <span className="review-row__name" title={item.description || undefined}>
          {name}
        </span>
        <span className="amount review-row__amount">{item.amount != null ? formatMoney(item.amount, currency) : '—'}</span>
        <button
          type="button"
          className="icon-btn review-row__expand"
          aria-expanded={open}
          aria-controls={bodyId}
          aria-label={`${open ? 'Collapse' : 'Expand'} ${name}`}
          onClick={toggle}
        >
          <span aria-hidden="true" className={`review-row__chevron${open ? ' review-row__chevron--open' : ''}`}>
            ▾
          </span>
        </button>
        <div className="review-row__facts">
          <span className="review-badge-source">{item.reason === 'awaiting_payment' ? 'Waiting for payment' : KIND_LABEL[item.kind] || item.kind}</span>
          <Confidence confidence={item.confidence} />
          <span>{item.date ? formatDate(item.date) : 'No date'}</span>
          <span>{item.account_name || 'No account'}</span>
        </div>
      </div>
      <div id={bodyId} className="review-row__body" hidden={!open}>
        {everOpened && children}
      </div>
    </div>
  )
}
