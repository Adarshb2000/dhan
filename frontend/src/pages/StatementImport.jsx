import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import * as api from '../api/statements.js'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import ColumnEditor from '../components/statements/ColumnEditor.jsx'
import RowsTable from '../components/statements/RowsTable.jsx'
import { detail, skippedLabel } from '../components/statements/helpers.js'
import { formatDate } from '../utils/format.js'
import '../components/statements/Statements.css'

// Preview of an uploaded statement: the mapping as dropdowns, the first rows, the counts, Import and Cancel.
export default function StatementImport() {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const { refresh } = useReviewCount()
  const [imp, setImp] = useState(null)
  const [dirty, setDirty] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [openColumns, setOpenColumns] = useState(false)
  const [showDuplicates, setShowDuplicates] = useState(false)
  const processing = imp?.status === 'processing'

  const show = useCallback((data) => setImp(data), [])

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
        setOpenColumns(data.mapping.header_row === null || data.counts.new + data.counts.duplicate === 0)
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
  const changed = dirty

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

  const applyMapping = (mapping) =>
    run(async () => {
      show(await api.saveMapping(imp.id, mapping))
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
            {imp.deposits > 0 ? ` · ${imp.deposits} fixed deposit ${imp.deposits === 1 ? 'row' : 'rows'} linked` : ''}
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

      <ColumnEditor
        mapping={imp.mapping}
        columns={imp.columns}
        source={imp.mapping_source}
        accountName={imp.account_name}
        busy={busy}
        disabled={processing}
        defaultOpen={openColumns}
        onApply={applyMapping}
        onDirtyChange={setDirty}
      />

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
                <span className="statement-skipped__row">{skippedLabel(s.line)}</span>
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
    </div>
  )
}
