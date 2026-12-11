import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { formatDate } from '../../utils/format.js'
import { applyImport, discardImport, uploadHoldings } from '../../api/investments.js'

function errorText(err, fallback) {
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

// The symbol first (the owner thinks in symbols), then the name and the ISIN to check against.
function label(item) {
  const parts = [item.symbol, item.name, item.isin].filter(Boolean)
  return parts.filter((p, i) => parts.indexOf(p) === i).join(' · ')
}

function DiffList({ title, items, render }) {
  if (!items.length) return null
  return (
    <div>
      <h3>
        {title} ({items.length})
      </h3>
      <ul>
        {items.map((item) => (
          <li key={item.isin}>{render(item)}</li>
        ))}
      </ul>
    </div>
  )
}

// initialPreview: an import that already exists on the server (a statement from email).
export default function ImportModal({ accounts, defaultAccountId, initialPreview, onClose, onDone }) {
  const [accountId, setAccountId] = useState(defaultAccountId || accounts[0]?.id || '')
  const [file, setFile] = useState(null)
  const [asOf, setAsOf] = useState('')
  const [preview, setPreview] = useState(initialPreview || null)
  const [targetAccount, setTargetAccount] = useState(initialPreview?.account_id || '')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [stale, setStale] = useState('')

  async function handleUpload(e) {
    e.preventDefault()
    if (!file) return
    setError('')
    setBusy(true)
    try {
      setPreview(await uploadHoldings({ accountId, file, asOf: asOf || undefined }))
    } catch (err) {
      setError(errorText(err, 'Could not read that file.'))
    } finally {
      setBusy(false)
    }
  }

  async function handleApply(force = false) {
    setError('')
    setStale('')
    if (!force && preview.row_count === 0 && !window.confirm('This statement has no holdings. Applying it removes every holding in the account. Apply anyway?')) {
      return
    }
    setBusy(true)
    try {
      await applyImport(preview.id, {
        force: force || preview.row_count === 0,
        accountId: preview.account_id ? undefined : targetAccount,
      })
      onDone('Holdings updated')
    } catch (err) {
      const detail = errorText(err, '')
      const newest = /\((\d{4}-\d{2}-\d{2})\)/.exec(detail)?.[1]
      if (err.response?.status === 409 && /older than/i.test(detail)) {
        setStale(
          `This statement (${formatDate(preview.as_of)}) is older than your current holdings` +
            `${newest ? ` (${formatDate(newest)})` : ''}. Apply anyway?`,
        )
      } else {
        setError(detail || 'Could not apply the import.')
      }
      setBusy(false)
    }
  }

  async function handleDiscard() {
    setBusy(true)
    try {
      await discardImport(preview.id)
    } catch {
      /* a pending import that cannot be discarded is harmless */
    }
    if (initialPreview) onDone('Statement discarded')
    else onClose()
  }

  if (preview) {
    const { added, changed, removed } = preview.diff
    const nothing = !added.length && !changed.length && !removed.length
    return (
      <Modal title="Review import" onClose={initialPreview ? onClose : handleDiscard}>
        <div className="account-form">
          {error && <div className="form-error">{error}</div>}
          <p className="portfolio-snapshot">
            {preview.filename} · {preview.row_count} holdings · as of {preview.as_of}
          </p>
          {preview.email_subject && <p className="portfolio-snapshot">{preview.email_subject}</p>}
          {!preview.account_id && (
            <div className="form-field">
              <label htmlFor="import-target">Apply to brokerage account</label>
              <select id="import-target" value={targetAccount} onChange={(e) => setTargetAccount(e.target.value)}>
                <option value="">Choose an account</option>
                {accounts.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name}
                  </option>
                ))}
              </select>
            </div>
          )}
          {preview.row_count === 0 && (
            <p className="portfolio-snapshot">
              No holdings were found in this statement. Applying it would remove every holding in the account.
            </p>
          )}
          {nothing && preview.row_count > 0 && <p className="portfolio-snapshot">No changes from your current holdings.</p>}
          <div className="import-diff">
            <DiffList
              title="Added"
              items={added}
              render={(r) => `${label(r)}: ${Number(r.quantity)} units`}
            />
            <DiffList
              title="Changed"
              items={changed}
              render={(c) =>
                `${label(c)}: ${Number(c.old_quantity)} to ${Number(c.new_quantity)} units` +
                (c.avg_cost_kept
                  ? ', avg cost kept'
                  : c.old_avg_cost !== c.new_avg_cost
                    ? `, avg cost ${c.old_avg_cost ?? '-'} to ${c.new_avg_cost ?? '-'}`
                    : '')
              }
            />
            <DiffList
              title="Removed"
              items={removed}
              render={(r) => `${label(r)}: ${Number(r.quantity)} units no longer held`}
            />
          </div>
          {preview.warnings.length > 0 && (
            <ul className="import-warnings">
              {preview.warnings.slice(0, 8).map((w) => (
                <li key={w}>{w}</li>
              ))}
              {preview.warnings.length > 8 && <li>and {preview.warnings.length - 8} more</li>}
            </ul>
          )}
          {stale && (
            <div className="form-error" role="alert">
              {stale}{' '}
              <button type="button" className="btn btn-secondary" onClick={() => handleApply(true)} disabled={busy}>
                Apply anyway
              </button>
            </div>
          )}
          <div className="modal__actions">
            <button type="button" className="btn btn-secondary" onClick={handleDiscard} disabled={busy}>
              Discard
            </button>
            <button type="button" className="btn btn-primary" onClick={() => handleApply(false)} disabled={busy || (!preview.account_id && !targetAccount)}>
              {busy ? 'Applying…' : 'Apply'}
            </button>
          </div>
        </div>
      </Modal>
    )
  }

  return (
    <Modal title="Import holdings" onClose={onClose}>
      <form className="account-form" onSubmit={handleUpload}>
        {error && <div className="form-error">{error}</div>}
        <label htmlFor="import-account">Brokerage account</label>
        <select id="import-account" value={accountId} onChange={(e) => setAccountId(e.target.value)} required>
          {accounts.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>

        <label htmlFor="import-file">Holdings file (.xlsx or .csv, up to 5 MB)</label>
        <input
          id="import-file"
          type="file"
          accept=".xlsx,.csv"
          onChange={(e) => setFile(e.target.files?.[0] || null)}
          required
        />

        <label htmlFor="import-asof">Holdings as of (optional, default today)</label>
        <input id="import-asof" type="date" value={asOf} onChange={(e) => setAsOf(e.target.value)} />

        <div className="modal__actions">
          <button type="button" className="btn btn-secondary" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy || !file || !accountId}>
            {busy ? 'Reading…' : 'Preview'}
          </button>
        </div>
      </form>
    </Modal>
  )
}
