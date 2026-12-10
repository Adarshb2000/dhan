import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import * as api from '../api/statements.js'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import { formatDate } from '../utils/format.js'
import { formatMoney } from '../utils/money.js'
import '../components/statements/Statements.css'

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

function detail(err, fallback) {
  const d = err.response?.data?.detail
  return typeof d === 'string' ? d : fallback
}

function toDraft(mapping) {
  return Object.fromEntries(Object.entries(mapping).map(([k, v]) => [k, v === null || v === undefined ? '' : String(v)]))
}

// unsigned_as is "debit" or "credit"; every other field is a number.
function fromDraft(draft) {
  return Object.fromEntries(
    Object.entries(draft).map(([k, v]) => [k, v === '' ? null : k === 'unsigned_as' ? v : Number(v)]),
  )
}

function RowsTable({ rows }) {
  return (
    <div className="statement-table-wrap" tabIndex={0} role="region" aria-label="Statement rows">
      <table className="statement-table">
        <thead>
          <tr>
            <th>Date</th>
            <th>Description</th>
            <th className="statement-table__num">Amount</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.line} className={r.state === 'duplicate' ? 'statement-table__dup' : undefined}>
              <td className="statement-table__date">{formatDate(r.date)}</td>
              <td className="statement-table__desc">
                {r.description}
                {r.low_confidence && (
                  <span className="statement-table__low"> Read by the model, please check</span>
                )}
              </td>
              <td className={`amount statement-table__num statement-table__amount statement-table__${r.direction}`}>
                {r.direction === 'debit' ? '-' : '+'}
                {formatMoney(r.amount)}
              </td>
              <td className="statement-table__status">
                {r.state === 'duplicate' && r.duplicate_of ? (
                  <Link to={`/transactions/${r.duplicate_of}`}>Already there</Link>
                ) : r.state === 'duplicate' ? (
                  'Already there'
                ) : r.state === 'added' ? (
                  'Added'
                ) : (
                  'New'
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

// Preview of an uploaded statement: the mapping as dropdowns, the first rows, the counts, Import and Cancel.
export default function StatementImport() {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const { refresh } = useReviewCount()
  const [imp, setImp] = useState(null)
  const [draft, setDraft] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [showMapping, setShowMapping] = useState(false)
  const [showDuplicates, setShowDuplicates] = useState(false)
  const processing = imp?.status === 'processing'

  const show = useCallback((data) => {
    setImp(data)
    setDraft(toDraft(data.mapping))
  }, [])

  // Pages read by the model take a while: look again until they are all done. A hidden tab waits, and looks
  // again as soon as it is shown.
  useEffect(() => {
    if (!processing) return undefined
    const look = () => {
      if (document.hidden) return
      api.getStatementImport(id).then(show).catch(() => {})
    }
    const timer = setInterval(look, 3000)
    document.addEventListener('visibilitychange', look)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', look)
    }
  }, [processing, id, show])

  useEffect(() => {
    api
      .getStatementImport(id)
      .then((data) => {
        show(data)
        setShowMapping(data.mapping.header_row === null || data.counts.new + data.counts.duplicate === 0)
      })
      .catch((err) => setLoadError(detail(err, 'Could not load this statement.')))
  }, [id, show])

  if (loadError) {
    return (
      <div className="page-container page-container--narrow">
        <div className="form-error">{loadError}</div>
        <Link to="/sync">Back to Sync data</Link>
      </div>
    )
  }
  if (!imp) {
    return (
      <div className="page-container page-container--narrow">
        <Skeleton count={3} height={120} />
      </div>
    )
  }

  const pending = imp.status === 'pending_review' || processing
  const applied = imp.status === 'applied'
  const total = imp.counts.new + imp.counts.duplicate
  const changed = JSON.stringify(fromDraft(draft)) !== JSON.stringify(imp.mapping)

  async function run(fn) {
    setBusy(true)
    setError('')
    try {
      await fn()
    } catch (err) {
      setError(detail(err, 'Something went wrong. Please try again.'))
    } finally {
      setBusy(false)
    }
  }

  const applyMapping = () =>
    run(async () => {
      show(await api.saveMapping(imp.id, fromDraft(draft)))
    })

  const doImport = () =>
    run(async () => {
      const done = await api.applyStatement(imp.id)
      show(done)
      refresh()
    })

  const cancel = () =>
    run(async () => {
      await api.discardStatement(imp.id)
      toast.info('Statement discarded')
      navigate('/sync')
    })

  if (applied) {
    return (
      <div className="page-container page-container--narrow">
        <h1 className="page-title">Statement imported</h1>
        <div className="statement-result glass">
          <p className="statement-result__big">{imp.added} added to Review</p>
          <p className="upload-status__detail">
            {imp.filename} · {imp.counts.duplicate} already in paisa · {imp.counts.skipped} skipped
          </p>
          <Link to="/review" className="btn btn-primary">
            Go to Review
          </Link>
          <Link to="/sync" className="statement-result__again">
            Import another statement
          </Link>
        </div>
      </div>
    )
  }

  return (
    <div className="page-container page-container--narrow">
      <h1 className="page-title">Review statement</h1>
      <p className="upload-status__detail">
        {imp.filename} · {imp.account_name}
        {imp.date_from && ` · ${formatDate(imp.date_from)} to ${formatDate(imp.date_to)}`}
      </p>

      {error && (
        <div className="form-error" role="alert">
          {error}
        </div>
      )}
      {imp.message && <p className="statement-note">{imp.message}</p>}
      {processing && imp.pages && (
        <p className="statement-note" role="status">
          {imp.pages.done + imp.pages.failed} of {imp.pages.total} pages read…
        </p>
      )}
      {imp.status === 'needs_password' && (
        <p className="statement-note">
          <Link to="/review">Enter the password in Review</Link> to read this PDF.
        </p>
      )}
      {imp.model_rows > 0 && (
        <p className="statement-note">
          {imp.model_rows} {imp.model_rows === 1 ? 'row was' : 'rows were'} read by the model. They are marked, and
          will show a low-confidence badge in Review.
        </p>
      )}

      <div className="statement-counts">
        <div className="statement-count statement-count--new">
          <strong>{imp.counts.new}</strong>
          <span>new</span>
        </div>
        <div className="statement-count statement-count--dup">
          <strong>{imp.counts.duplicate}</strong>
          <span>already in paisa</span>
        </div>
        <div className="statement-count statement-count--skip">
          <strong>{imp.counts.skipped}</strong>
          <span>skipped</span>
        </div>
      </div>

      <section className="statement-section glass">
        <button type="button" className="statement-section__head" aria-expanded={showMapping} disabled={processing} onClick={() => setShowMapping((v) => !v)}>
          <span>Columns</span>
          <span className="statement-section__hint">{showMapping ? 'Hide' : 'Check or change'}</span>
        </button>
        {showMapping && !processing && (
          <div className="statement-mapping">
            <div className="form-field">
              <label htmlFor="map-header_row">Header row (row number in the file)</label>
              <input
                id="map-header_row"
                type="number"
                min="1"
                inputMode="numeric"
                value={draft.header_row}
                onChange={(e) => setDraft({ ...draft, header_row: e.target.value })}
              />
            </div>
            {FIELDS.map((f) => (
              <div className="form-field" key={f.key}>
                <label htmlFor={`map-${f.key}`}>{f.label}</label>
                <select id={`map-${f.key}`} value={draft[f.key]} onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })}>
                  <option value="">{f.required ? 'Choose a column' : 'Not in this file'}</option>
                  {imp.columns.map((label, index) => (
                    <option key={index} value={index}>
                      {label}
                    </option>
                  ))}
                </select>
              </div>
            ))}
            {draft.amount !== '' && (
              <div className="form-field">
                <label htmlFor="map-unsigned_as">Amounts without Dr/Cr are</label>
                <select id="map-unsigned_as" value={draft.unsigned_as || 'credit'} onChange={(e) => setDraft({ ...draft, unsigned_as: e.target.value })}>
                  <option value="debit">Money out</option>
                  <option value="credit">Money in</option>
                </select>
              </div>
            )}
            <button type="button" className="btn btn-secondary btn-block" disabled={busy || !changed} onClick={applyMapping}>
              {busy ? 'Reading…' : 'Apply columns'}
            </button>
          </div>
        )}
      </section>

      {imp.preview.length > 0 && (
        <section className="statement-section">
          <h2 className="statement-heading">First {imp.preview.length} new rows</h2>
          <RowsTable rows={imp.preview} />
          {imp.counts.new > imp.preview.length && (
            <p className="upload-status__detail">and {imp.counts.new - imp.preview.length} more new rows.</p>
          )}
        </section>
      )}

      {imp.duplicates.length > 0 && (
        <section className="statement-section glass">
          <button
            type="button"
            className="statement-section__head"
            aria-expanded={showDuplicates}
            onClick={() => setShowDuplicates((v) => !v)}
          >
            <span>Already in paisa ({imp.counts.duplicate})</span>
            <span className="statement-section__hint">{showDuplicates ? 'Hide' : 'Show'}</span>
          </button>
          {showDuplicates && (
            <>
              <p className="upload-status__detail">These are not imported again. Open one to see the transaction it matched.</p>
              <RowsTable rows={imp.duplicates} />
              {imp.counts.duplicate > imp.duplicates.length && (
                <p className="upload-status__detail">and {imp.counts.duplicate - imp.duplicates.length} more.</p>
              )}
            </>
          )}
        </section>
      )}

      {imp.skipped.length > 0 && (
        <section className="statement-section">
          <h2 className="statement-heading">Skipped ({imp.counts.skipped})</h2>
          <ul className="statement-skipped">
            {imp.skipped.map((s) => (
              <li key={s.line}>
                <span className="statement-skipped__row">{s.line >= 1000000 ? `Page ${Math.floor((s.line % 1000000) / 10000)}` : `Row ${s.line}`}</span>
                <span className="statement-skipped__text">{s.text || '(empty)'}</span>
                <span className="statement-skipped__reason">{s.reason}</span>
              </li>
            ))}
          </ul>
          {imp.counts.skipped > imp.skipped.length && (
            <p className="upload-status__detail">and {imp.counts.skipped - imp.skipped.length} more.</p>
          )}
        </section>
      )}

      {pending && (
        <div className="statement-actions">
          <button type="button" className="btn btn-secondary" disabled={busy} onClick={cancel}>
            Cancel
          </button>
          <button type="button" className="btn btn-primary" disabled={busy || imp.counts.new === 0 || changed || processing} onClick={doImport}>
            {busy ? 'Working…' : `Import ${imp.counts.new} new`}
          </button>
        </div>
      )}
      {pending && imp.counts.new === 0 && total > 0 && (
        <p className="upload-status__detail">Everything in this file is already in paisa.</p>
      )}
      {changed && pending && <p className="upload-status__detail">Apply the column changes before importing.</p>}
    </div>
  )
}
