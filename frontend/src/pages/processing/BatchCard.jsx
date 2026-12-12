import { useState } from 'react'
import { formatWhen } from '../../mail/format.js'
import { BAR_ORDER, STAGES, STAGE_LABEL, batchKicker, batchTitle, describe, doneCount, stageOf, timeLeft } from './model.js'
import Chevron from './Chevron.jsx'
import useAnimatedNumber from './useAnimatedNumber.js'
import usePagedTasks from './usePagedTasks.js'

const GLYPHS = {
  mail_import: 'M3 6h18v12H3zM3 7l9 6 9-6M7 20h10',
  statement: 'M6 3h12v18H6zM9 8h6M9 12h6M9 16h4',
  mail: 'M3 6h18v12H3zM3 7l9 6 9-6',
  sms: 'M4 5h16v11H8l-4 4V5z',
  upload: 'M6 3h12v18l-3-2-3 2-3-2-3 2zM9 8h6M9 12h6',
}

const TYPE_NAME = { sms: 'SMS', email: 'Email', receipt: 'Receipt', statement_page: 'Statement page' }

function Glyph({ d }) {
  return (
    <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true">
      <path d={d} />
    </svg>
  )
}

// A list of items with a "Show more" button, shared by a batch and by the flat list of one stage.
export function ItemList({ paged, onOpenItem, empty }) {
  const { items, more, busy, error, loadMore } = paged
  return (
    <>
      {error && <p role="alert" className="upload-error">{error}</p>}
      {items === null && !error && <div className="batch__loading" aria-busy="true">Loading items…</div>}
      {items !== null && items.length === 0 && <p className="batch__empty">{empty}</p>}
      {items !== null && items.length > 0 && (
        <ul className="batch__list">
          {items.map((t) => (
            <Item key={t.id} task={t} onOpen={onOpenItem} />
          ))}
        </ul>
      )}
      {more && (
        <button type="button" className="btn btn-secondary batch__more" disabled={busy} onClick={loadMore}>
          {busy ? 'Loading…' : 'Show more'}
        </button>
      )}
    </>
  )
}

export function Item({ task, onOpen }) {
  const state = describe(task)
  const stage = stageOf(task)
  return (
    <li>
      <button type="button" className="batch-item" onClick={() => onOpen(task.id)} aria-label={`${task.summary}: ${state.text}. Open details`}>
        <span className={`batch-item__mark st st--${stage}`} aria-hidden="true" />
        <span className="batch-item__body">
          <span className="batch-item__summary">{task.summary}</span>
          <span className={`batch-item__state batch-item__state--${state.tone}`}>{state.text}</span>
        </span>
        <span className="batch-item__meta">
          <span>{TYPE_NAME[task.type] || 'Item'}</span>
          <span>{formatWhen(task.created_at)}</span>
        </span>
        <Chevron className="batch-item__chev" />
      </button>
    </li>
  )
}

// One batch: its progress as a segmented bar, the count of every stage, the time left while it runs, and its items.
export default function BatchCard({ batch, nowMs, refreshKey, open, onToggle, onOpenItem, onOpenBatch }) {
  const [only, setOnly] = useState(null) // a stage chosen inside this batch
  const paged = usePagedTasks({ batch: batch.id, stage: only, enabled: open, refreshKey })
  const total = Math.max(batch.total, 1)
  const done = doneCount(batch)
  const pct = useAnimatedNumber(Math.floor((done / total) * 100))
  const left = batch.running ? timeLeft(batch, nowMs) : null
  const stillReading = ['uploading', 'queued', 'running'].includes(batch.import_status)

  const bodyId = `batch-${batch.id}`
  const summaryText = STAGES.filter((s) => batch.counts[s.id] > 0)
    .map((s) => `${batch.counts[s.id]} ${s.label.toLowerCase()}`)
    .join(', ')

  return (
    <li className={`batch card card--flush${batch.running ? ' batch--running' : ''}`}>
      <button type="button" className="batch__head" aria-expanded={open} aria-controls={bodyId} onClick={() => onToggle(batch.id)}
        aria-label={`${batchTitle(batch)}, ${batch.total} items, ${summaryText}`}>
        <span className="batch__icon" aria-hidden="true">
          <Glyph d={GLYPHS[batch.kind] || GLYPHS.upload} />
        </span>
        <span className="batch__title">
          <span className="batch__kicker">{batchKicker(batch)}</span>
          <span className="batch__name">{batchTitle(batch)}</span>
          <span className="batch__when">
            <span>Started {formatWhen(batch.started_at)} <span aria-hidden="true">·&nbsp;</span></span>
            <span>{batch.total.toLocaleString('en-IN')} {batch.total === 1 ? 'item' : 'items'}</span>
          </span>
        </span>
        <span className="batch__percent" aria-hidden="true">
          <span className="batch__percent-num">{pct}</span>
          <span className="batch__percent-unit">%</span>
        </span>
        <Chevron className={`batch__chev${open ? ' batch__chev--open' : ''}`} />
      </button>

      <div className="batch__progress">
        <div className="bar" role="progressbar" aria-valuemin={0} aria-valuemax={batch.total} aria-valuenow={done} aria-label={`${batchTitle(batch)} progress`}>
          {BAR_ORDER.map((id) => (
            <span key={id} className={`bar__seg st st--${id}`} style={{ width: `${(batch.counts[id] / total) * 100}%` }} />
          ))}
        </div>
        <ul className="legend">
          {STAGES.filter((s) => batch.counts[s.id] > 0).map((s) => (
            <li key={s.id}>
              <button type="button" className={`legend__item st st--${s.id}`} aria-pressed={only === s.id}
                onClick={() => { setOnly(only === s.id ? null : s.id); if (!open) onOpenBatch(batch.id) }}
                title={`Show only ${STAGE_LABEL[s.id].toLowerCase()} in this batch`}>
                <span className="legend__dot" aria-hidden="true" />
                <span className="legend__count">{batch.counts[s.id].toLocaleString('en-IN')}</span>
                <span className="legend__label">{s.label}</span>
              </button>
            </li>
          ))}
          {batch.running && (
            <li className="legend__eta" role="status">
              {left || (stillReading ? 'Still reading the mail…' : 'Working…')}
            </li>
          )}
        </ul>
      </div>

      {open && (
        <div id={bodyId} className="batch__items">
          <ItemList paged={paged} onOpenItem={onOpenItem} empty="Nothing in this batch matches." />
        </div>
      )}
    </li>
  )
}
