import { useEffect, useState } from 'react'
import './Statements.css'

const FIELDS = [
  { key: 'date', label: 'Date', required: true },
  { key: 'description', label: 'Description' },
  { key: 'reference', label: 'Reference' },
  { key: 'debit', label: 'Money out (debit)' },
  { key: 'credit', label: 'Money in (credit)' },
  { key: 'amount', label: 'Amount (one column)' },
  { key: 'type', label: 'Dr / Cr column' },
  { key: 'balance', label: 'Balance' },
]

function toDraft(mapping) {
  return Object.fromEntries(Object.entries(mapping).map(([k, v]) => [k, v === null || v === undefined ? '' : String(v)]))
}

// unsigned_as is "debit" or "credit"; every other field is a number.
function fromDraft(draft) {
  return Object.fromEntries(
    Object.entries(draft).map(([k, v]) => [k, v === '' ? null : k === 'unsigned_as' ? v : Number(v)]),
  )
}

// The column dropdowns of one statement, or of a group of statements with the same header.
// mapping / columns: from the server. source: detected | saved | user. onApply(mapping) saves them.
// onDirtyChange(bool) tells the page there are choices not applied yet (Add stays off until they are).
export default function ColumnEditor({
  idPrefix = 'map',
  title = 'Columns',
  mapping,
  columns,
  source,
  accountName,
  busy,
  disabled,
  defaultOpen,
  onApply,
  onDirtyChange,
}) {
  const [draft, setDraft] = useState(() => toDraft(mapping))
  const [open, setOpen] = useState(Boolean(defaultOpen))
  const key = JSON.stringify(mapping)
  useEffect(() => {
    setDraft(toDraft(JSON.parse(key)))
  }, [key])
  const changed = JSON.stringify(fromDraft(draft)) !== key
  useEffect(() => {
    onDirtyChange?.(changed)
    return () => onDirtyChange?.(false)
  }, [changed, onDirtyChange])

  const field = (name) => `${idPrefix}-${name}`
  return (
    <section className="statement-section glass">
      <button type="button" className="statement-section__head" aria-expanded={open} disabled={disabled} onClick={() => setOpen((v) => !v)}>
        <span>{title}</span>
        <span className="statement-section__hint">{open ? 'Hide' : 'Check or change'}</span>
      </button>
      {source === 'saved' && (
        <p className="statement-note">
          Columns from your last import of {accountName || 'this account'}: check them before adding.
        </p>
      )}
      {open && !disabled && (
        <div className="statement-mapping">
          <div className="form-field">
            <label htmlFor={field('header_row')}>Header row (row number in the file)</label>
            <input
              id={field('header_row')}
              type="number"
              min="1"
              inputMode="numeric"
              value={draft.header_row}
              onChange={(e) => setDraft({ ...draft, header_row: e.target.value })}
            />
          </div>
          {FIELDS.map((f) => (
            <div className="form-field" key={f.key}>
              <label htmlFor={field(f.key)}>{f.label}</label>
              <select id={field(f.key)} value={draft[f.key]} onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })}>
                <option value="">{f.required ? 'Choose a column' : 'Not in this file'}</option>
                {columns.map((label, index) => (
                  <option key={index} value={index}>
                    {label}
                  </option>
                ))}
              </select>
            </div>
          ))}
          {draft.amount !== '' && (
            <div className="form-field">
              <label htmlFor={field('unsigned_as')}>Amounts without Dr/Cr are</label>
              <select id={field('unsigned_as')} value={draft.unsigned_as || 'credit'} onChange={(e) => setDraft({ ...draft, unsigned_as: e.target.value })}>
                <option value="debit">Money out</option>
                <option value="credit">Money in</option>
              </select>
            </div>
          )}
          <button type="button" className="btn btn-secondary btn-block" disabled={busy || !changed} onClick={() => onApply(fromDraft(draft))}>
            {busy ? 'Reading…' : 'Apply columns'}
          </button>
        </div>
      )}
      {changed && <p className="upload-status__detail">Apply the column changes before adding.</p>}
    </section>
  )
}
