// The kinds of loose Review items, in the order their sections appear. A kind not listed falls into "Other".
export const SECTIONS = [
  { id: 'unlinked', label: 'Needs account' },
  { id: 'possible_duplicate', label: 'Duplicates' },
  { id: 'possible_transfer', label: 'Transfers' },
  { id: 'potential_match', label: 'Possible matches' },
  { id: 'fixed_deposit', label: 'Fixed deposits' },
  { id: 'transaction', label: 'New' },
  // An order mail whose payment has not arrived (Phase 22.21): listed apart, closed until opened, never counted.
  { id: 'awaiting_payment', label: 'Waiting for their payment' },
]
export const OTHER = { id: 'other', label: 'Other' }
export const WAITING_SECTION = 'awaiting_payment'

export function sectionOf(item) {
  if (item.kind === 'unlinked' && item.reason === 'awaiting_payment') return WAITING_SECTION
  return (SECTIONS.find((s) => s.id === item.kind) || OTHER).id
}

// Splits loose items into their non-empty sections, keeping each section's own order.
export function groupLoose(items) {
  const buckets = new Map([...SECTIONS, OTHER].map((s) => [s.id, { ...s, items: [] }]))
  for (const item of items) buckets.get(sectionOf(item)).items.push(item)
  return [...buckets.values()].filter((s) => s.items.length > 0)
}

// One collapsible section of Review: a heading with the count, "Select all" for the items a bulk dismiss may
// take, and the cards below. ``children`` is only rendered while open.
export default function ReviewSection({ section, open, onToggle, bulkCount, allSelected, onSelectAll, view, headExtra, children }) {
  const bodyId = `review-section-${section.id}`
  return (
    <section className="review-section" aria-label={section.label}>
      <div className="review-section__head">
        <button
          type="button"
          className="review-section__toggle"
          aria-expanded={open}
          aria-controls={bodyId}
          onClick={() => onToggle(section.id)}
        >
          <span aria-hidden="true" className={`review-row__chevron${open ? ' review-row__chevron--open' : ''}`}>
            ▾
          </span>
          <strong>{section.label}</strong>
          <span className="review-section__count">{section.items.length}</span>
        </button>
        {headExtra}
        {bulkCount > 0 && (
          <label className="review-section__all">
            <input type="checkbox" checked={allSelected} onChange={() => onSelectAll(section)} />
            <span>Select all</span>
          </label>
        )}
      </div>
      <div id={bodyId} className={`review-list review-list--${view}`} hidden={!open}>
        {open && children}
      </div>
    </section>
  )
}
