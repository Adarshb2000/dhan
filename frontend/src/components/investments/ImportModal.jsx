import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import { applyImport, discardImport, uploadHoldings } from '../../api/investments.js'

function errorText(err, fallback) {
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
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

export default function ImportModal({ accounts, defaultAccountId, onClose, onDone }) {
  const [accountId, setAccountId] = useState(defaultAccountId || accounts[0]?.id || '')
  const [file, setFile] = useState(null)
  const [asOf, setAsOf] = useState('')
  const [preview, setPreview] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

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
    setBusy(true)
    try {
      await applyImport(preview.id, { force })
      onDone('Holdings updated')
    } catch (err) {
      if (err.response?.status === 409 && !force && window.confirm(`${errorText(err, 'This file is older than your current holdings.')}\n\nApply it anyway?`)) {
        setBusy(false)
        return handleApply(true)
      }
      setError(errorText(err, 'Could not apply the import.'))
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
    onClose()
  }

  if (preview) {
    const { added, changed, removed } = preview.diff
    const nothing = !added.length && !changed.length && !removed.length
    return (
      <Modal title="Review import" onClose={handleDiscard}>
        <div className="account-form">
          {error && <div className="form-error">{error}</div>}
          <p className="portfolio-snapshot">
            {preview.filename} · {preview.row_count} holdings · as of {preview.as_of}
          </p>
          {nothing && <p className="portfolio-snapshot">No changes from your current holdings.</p>}
          <div className="import-diff">
            <DiffList
              title="Added"
              items={added}
              render={(r) => `${r.name}: ${Number(r.quantity)} units`}
            />
            <DiffList
              title="Changed"
              items={changed}
              render={(c) =>
                `${c.name}: ${Number(c.old_quantity)} to ${Number(c.new_quantity)} units` +
                (c.old_avg_cost !== c.new_avg_cost ? `, avg cost ${c.old_avg_cost ?? '-'} to ${c.new_avg_cost ?? '-'}` : '')
              }
            />
            <DiffList
              title="Removed"
              items={removed}
              render={(r) => `${r.name}: ${Number(r.quantity)} units no longer held`}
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
          <div className="modal__actions">
            <button type="button" className="btn btn-ghost" onClick={handleDiscard} disabled={busy}>
              Discard
            </button>
            <button type="button" className="btn btn-primary" onClick={() => handleApply(false)} disabled={busy}>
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
          <button type="button" className="btn btn-ghost" onClick={onClose}>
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
