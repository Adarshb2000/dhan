import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useParams } from 'react-router-dom'
import * as api from '../api/statements.js'
import ColumnEditor from '../components/statements/ColumnEditor.jsx'
import RowsTable from '../components/statements/RowsTable.jsx'
import { detail, skippedLabel } from '../components/statements/helpers.js'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { formatDate } from '../utils/format.js'
import '../components/statements/Statements.css'

const POLL_MS = 3000
const MAX_POLLS = 400 // about twenty minutes of a visible tab, then the user looks again by reloading
const STATUS_WORDS = {
  pending_review: 'Ready',
  processing: 'Reading',
  needs_password: 'Locked',
  applied: 'Added',
}

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`

// One column editor for a group of files that share a header. Reports unapplied choices to the page.
function GroupEditor({ group, batchId, accountName, busy, defaultOpen, onApply, onDirty }) {
  const key = `${group.signature || ''}-${group.mapping.header_row}-${group.import_ids[0]}`
  const report = useCallback((flag) => onDirty(key, flag), [onDirty, key])
  return (
    <ColumnEditor
      idPrefix={`map-${group.import_ids[0].slice(0, 8)}`}
      title={group.import_ids.length > 1 ? `Columns for ${plural(group.import_ids.length, 'file')}` : 'Columns'}
      mapping={group.mapping}
      columns={group.columns}
      source={group.mapping_source}
      accountName={accountName}
      busy={busy}
      defaultOpen={defaultOpen}
      onApply={(mapping) => onApply(batchId, group, mapping)}
      onDirtyChange={report}
    />
  )
}

function FileSection({ file, fileNames, open, onToggle, onRemove, busy }) {
  const removable = file.id && file.status !== 'applied'
  const counts = file.counts
  return (
    <section className="statement-section glass statement-file">
      <div className="statement-file__bar">
        <button type="button" className="statement-section__head statement-file__head" aria-expanded={open} onClick={onToggle}>
          <span className="statement-file__name">{file.filename}</span>
          <span className="statement-section__hint">
            {counts ? `${counts.new} new` : STATUS_WORDS[file.status] || ''}
            {open ? ' · Hide' : ' · Show'}
          </span>
        </button>
        {removable && (
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={busy}
            aria-label={`Remove ${file.filename}`}
            onClick={onRemove}
          >
            Remove
          </button>
        )}
      </div>
      {open && (
        <div className="statement-file__body">
          <p className="upload-status__detail">
            <span className={`chip ${file.status === 'applied' ? 'chip--positive' : file.status === 'pending_review' ? '' : 'chip--warning'}`}>
              {STATUS_WORDS[file.status] || file.status}
            </span>{' '}
            {counts &&
              `${counts.new} new · ${counts.duplicate} already in paisa${file.repeated ? ` · ${file.repeated} repeated from another file` : ''} · ${counts.skipped} skipped`}
            {file.date_from && ` · ${formatDate(file.date_from)} to ${formatDate(file.date_to)}`}
          </p>
          {file.message && <p className="statement-note">{file.message}</p>}
          {file.model_rows > 0 && (
            <p className="statement-note">
              {plural(file.model_rows, 'row')} read by the model. Check {file.model_rows === 1 ? 'it' : 'them'} in Review.
            </p>
          )}
          {file.preview.length > 0 && (
            <>
              <RowsTable rows={file.preview} fileNames={fileNames} />
              {counts.new > file.preview.length && (
                <p className="upload-status__detail">and {counts.new - file.preview.length} more new rows.</p>
              )}
            </>
          )}
          {file.duplicates.length > 0 && (
            <>
              <h3 className="statement-heading">Already there or repeated ({counts.duplicate + file.repeated})</h3>
              <RowsTable rows={file.duplicates} fileNames={fileNames} />
            </>
          )}
          {file.skipped.length > 0 && (
            <>
              <h3 className="statement-heading">Skipped ({counts.skipped})</h3>
              <ul className="statement-skipped">
                {file.skipped.slice(0, 10).map((s) => (
                  <li key={s.line}>
                    <span className="statement-skipped__row">{skippedLabel(s.line)}</span>
                    <span className="statement-skipped__text">{s.text || '(empty)'}</span>
                    <span className="statement-skipped__reason">{s.reason}</span>
                  </li>
                ))}
              </ul>
              {counts.skipped > 10 && <p className="upload-status__detail">and {counts.skipped - 10} more.</p>}
            </>
          )}
        </div>
      )}
    </section>
  )
}

// Preview of an upload of several statements: one set of columns per header layout, every file's rows, one Add all.
export default function StatementBatch() {
  const { batchId } = useParams()
  const location = useLocation()
  const toast = useToast()
  const { refresh } = useReviewCount()
  const problems = location.state?.problems || []
  const [view, setView] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [dirty, setDirty] = useState({})
  const [open, setOpen] = useState({})
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(false)
  const [approved, setApproved] = useState(null)
  const polls = useRef(0)
  const initial = useRef(true)

  const reading = view?.blocked.some((b) => b.reason === 'processing') || false

  const show = useCallback((data) => {
    setView(data)
    if (initial.current) {
      initial.current = false
      setOpen(Object.fromEntries(data.files.filter((f) => f.id).map((f) => [f.id, data.files.length <= 3])))
    }
  }, [])

  useEffect(() => {
    api
      .getStatementBatch(batchId)
      .then(show)
      .catch((err) => setLoadError(detail(err, 'Could not load these statements.')))
  }, [batchId, show])

  // Pages read by the model take a while: look again until they are all done, as the single page does. A hidden
  // tab waits and looks again when it is shown.
  useEffect(() => {
    if (!reading) return undefined
    polls.current = 0
    const look = () => {
      if (document.hidden || polls.current >= MAX_POLLS) return
      polls.current += 1
      api.getStatementBatch(batchId).then(show).catch(() => {})
    }
    const timer = setInterval(look, POLL_MS)
    document.addEventListener('visibilitychange', look)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', look)
    }
  }, [reading, batchId, show])

  const onDirty = useCallback((key, flag) => {
    setDirty((current) => (Boolean(current[key]) === flag ? current : { ...current, [key]: flag }))
  }, [])

  const fileNames = useMemo(
    () => Object.fromEntries((view?.files || []).filter((f) => f.id).map((f) => [f.id, f.filename])),
    [view],
  )

  if (loadError) {
    return (
      <div className="page-container page-container--narrow">
        <div className="form-error">{loadError}</div>
        <Link to="/sync">Back to Sync data</Link>
      </div>
    )
  }
  if (!view) {
    return (
      <div className="page-container page-container--narrow">
        <Skeleton count={3} height={120} />
      </div>
    )
  }

  const { totals } = view
  const locked = view.blocked.filter((b) => b.reason === 'needs_password')
  const waiting = view.blocked.filter((b) => b.reason === 'processing')
  const unapplied = Object.values(dirty).some(Boolean)
  const allAdded = totals.pending === 0 && totals.applied > 0 && view.blocked.length === 0
  const stillPending = view.files.filter((f) => f.id && f.status !== 'applied')
  const shown = [...stillPending, ...view.files.filter((f) => f.id && f.status === 'applied')]
  const notTaken = [...problems, ...view.files.filter((f) => !f.id && f.error)]
  const alreadyAdded = view.files.filter((f) => f.already_added)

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

  const applyColumns = (id, group, mapping) =>
    run(async () => {
      show(await api.saveBatchMapping(id, { importId: group.import_ids[0] }, mapping))
    })

  const unlock = (e) => {
    e.preventDefault()
    return run(async () => {
      const result = await api.unlockStatementBatch(batchId, password, remember)
      setPassword('')
      toast.info(
        result.locked.length
          ? `${plural(result.opened.length, 'file')} unlocked, ${result.locked.length} still locked`
          : `${plural(result.opened.length, 'file')} unlocked`,
      )
      show(await api.getStatementBatch(batchId))
    })
  }

  const removeFile = (file) =>
    run(async () => {
      show(await api.discardBatchFile(batchId, file.id))
      toast.info('File removed')
    })

  const addAll = () =>
    run(async () => {
      show(await api.applyStatementBatch(batchId))
      refresh()
    })

  const approveAll = () =>
    run(async () => {
      const done = await api.approveAllStatementBatch(batchId)
      setApproved(done.approved)
      refresh()
    })

  const whyNot = view.blocked.length
    ? `${plural(view.blocked.length, 'file')} still ${waiting.length && !locked.length ? 'being read' : 'locked or being read'}. Unlock or remove ${view.blocked.length === 1 ? 'it' : 'them'} to add the rest.`
    : unapplied
      ? 'Apply the column changes before adding.'
      : totals.new === 0
        ? 'Everything here is already in paisa.'
        : ''

  if (allAdded) {
    return (
      <div className="page-container page-container--narrow">
        <h1 className="page-title">Statements added</h1>
        <div className="statement-result glass">
          <p className="statement-result__big">{totals.added} added to Review</p>
          <p className="upload-status__detail">
            {plural(totals.applied, 'file')} · {totals.duplicate} already in paisa{totals.repeated ? ` · ${totals.repeated} repeated across files` : ''} · {totals.skipped} skipped
            {totals.deposits > 0 ? ` · ${totals.deposits} fixed deposit ${totals.deposits === 1 ? 'row' : 'rows'} linked` : ''}
          </p>
          {error && (
            <div className="form-error" role="alert">
              {error}
            </div>
          )}
          {approved === null ? (
            <button type="button" className="btn btn-secondary" disabled={busy || totals.added === 0} onClick={approveAll}>
              {busy ? 'Working…' : 'Approve all'}
            </button>
          ) : (
            <p className="upload-status__detail" role="status">
              {plural(approved, 'transaction')} approved.
            </p>
          )}
          <Link to="/review" className="btn btn-primary">
            Go to Review
          </Link>
          <Link to="/sync" className="statement-result__again">
            Import more statements
          </Link>
        </div>
      </div>
    )
  }

  return (
    <div className="page-container page-container--narrow">
      <h1 className="page-title">Review statements</h1>
      <p className="upload-status__detail">
        {plural(totals.files, 'file')} · {view.account_name}
      </p>

      {error && (
        <div className="form-error" role="alert">
          {error}
        </div>
      )}
      {notTaken.length > 0 && (
        <ul className="statement-note statement-problems" aria-label="Files that were not taken">
          {notTaken.map((f, i) => (
            <li key={`${f.filename}-${i}`}>
              <strong>{f.filename}</strong>: {f.error}
            </li>
          ))}
        </ul>
      )}
      {alreadyAdded.length > 0 && !notTaken.length && (
        <p className="statement-note">{plural(alreadyAdded.length, 'file')} already added before, left out.</p>
      )}

      <div className="statement-counts statement-counts--four">
        <div className="statement-count statement-count--new">
          <strong>{totals.new}</strong>
          <span>new</span>
        </div>
        <div className="statement-count statement-count--dup">
          <strong>{totals.duplicate}</strong>
          <span>already in paisa</span>
        </div>
        <div className="statement-count statement-count--dup">
          <strong>{totals.repeated}</strong>
          <span>repeated across files</span>
        </div>
        <div className="statement-count statement-count--skip">
          <strong>{totals.skipped}</strong>
          <span>skipped</span>
        </div>
      </div>

      {locked.length > 0 && (
        <form className="statement-section glass statement-unlock" onSubmit={unlock}>
          <h2 className="statement-heading">{plural(locked.length, 'file')} locked</h2>
          <p className="upload-status__detail">One password is tried on all of them. Files it does not open stay locked.</p>
          <div className="form-field">
            <label htmlFor="batch-password">PDF password</label>
            <input
              id="batch-password"
              type="password"
              autoComplete="off"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
          <label className="statement-unlock__remember">
            <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} /> Remember this password
          </label>
          <button type="submit" className="btn btn-secondary btn-block" disabled={busy || !password}>
            {busy ? 'Trying…' : `Unlock ${plural(locked.length, 'file')}`}
          </button>
        </form>
      )}

      {waiting.length > 0 && (
        <section className="statement-section glass" aria-live="polite">
          <h2 className="statement-heading">Reading PDF pages</h2>
          {waiting.map((b) => {
            const file = view.files.find((f) => f.id === b.id)
            const total = file?.pages?.total || 0
            const done = (file?.pages?.done || 0) + (file?.pages?.failed || 0)
            return (
              <div key={b.id} className="statement-progress">
                <span className="statement-progress__name">{b.filename}</span>
                <div className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={total} aria-valuenow={done} aria-label={`Pages read of ${b.filename}`}>
                  <div className="progress__fill" style={{ width: total ? `${(done / total) * 100}%` : '0%' }} />
                </div>
                <span className="upload-status__detail">{total ? `${done} of ${total} pages` : 'Waiting'}</span>
              </div>
            )
          })}
        </section>
      )}

      {view.layouts.map((group) => (
        <GroupEditor
          key={`${group.signature || ''}-${group.mapping.header_row}-${group.import_ids[0]}`}
          group={group}
          batchId={batchId}
          accountName={view.account_name}
          busy={busy}
          defaultOpen={group.mapping.header_row === null}
          onApply={applyColumns}
          onDirty={onDirty}
        />
      ))}

      <h2 className="statement-heading">Files</h2>
      {shown.map((file) => (
        <FileSection
          key={file.id}
          file={file}
          fileNames={fileNames}
          open={Boolean(open[file.id])}
          onToggle={() => setOpen((current) => ({ ...current, [file.id]: !current[file.id] }))}
          onRemove={() => removeFile(file)}
          busy={busy}
        />
      ))}

      <div className="statement-actions">
        <Link to="/sync" className="btn btn-secondary">
          Back
        </Link>
        <button
          type="button"
          className="btn btn-primary"
          disabled={busy || view.blocked.length > 0 || unapplied || totals.new === 0}
          aria-describedby="batch-why"
          onClick={addAll}
        >
          {busy ? 'Working…' : `Add all ${totals.new} transactions`}
        </button>
      </div>
      <p id="batch-why" className="upload-status__detail" role="status">
        {whyNot}
      </p>
    </div>
  )
}
