import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { listAccounts } from '../../api/accounts.js'
import { uploadStatement, uploadStatementBatch } from '../../api/statements.js'
import './Statements.css'

const ALLOWED = /\.(csv|xlsx|pdf)$/i
const MAX_FILES = 24
// Only these can import a statement. A fixed deposit, cash and a brokerage account have none (the server refuses them too).
const ACCOUNT_TYPES = ['bank', 'credit_card', 'wallet']

function errorMessage(err, several) {
  const status = err.response?.status
  if (status === 413) {
    const text = err.response?.data?.detail
    if (typeof text === 'string') return text
    return several ? 'That is more than the server accepts in one go. Choose fewer files, each up to 10 MB.' : 'That file is larger than 10 MB.'
  }
  if (status === 415) return err.response?.data?.detail || 'Upload a .csv, .xlsx or .pdf file.'
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : 'Upload failed. Please try again.'
}

// Sync data page, "Bank and card statements": pick the account, choose one file or several, then the preview screen.
// accounts: the user's accounts when the page already has them (else this loads them).
export default function StatementUpload({ accounts: given }) {
  const navigate = useNavigate()
  const inputRef = useRef(null)
  const [accounts, setAccounts] = useState(given ? given.filter((a) => ACCOUNT_TYPES.includes(a.type)) : null)
  const [accountId, setAccountId] = useState('')
  const [progress, setProgress] = useState(null)
  const [error, setError] = useState('')
  const busy = progress !== null

  useEffect(() => {
    if (accounts !== null) {
      setAccountId((current) => current || accounts[0]?.id || '')
      return
    }
    listAccounts()
      .then((all) => {
        const usable = all.filter((a) => ACCOUNT_TYPES.includes(a.type))
        setAccounts(usable)
        setAccountId((current) => current || usable[0]?.id || '')
      })
      .catch(() => setAccounts([]))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function handleFiles(list) {
    if (list.length === 0 || busy) return
    if (list.length > MAX_FILES) {
      setError(`Choose up to ${MAX_FILES} files at a time.`)
      return
    }
    const bad = list.find((f) => !ALLOWED.test(f.name))
    if (bad) {
      setError(/\.xls$/i.test(bad.name) ? 'Save it as .xlsx or CSV.' : 'Upload .csv, .xlsx or .pdf files.')
      return
    }
    setError('')
    setProgress(0)
    try {
      if (list.length === 1) {
        const imp = await uploadStatement({ accountId, file: list[0], onProgress: setProgress })
        navigate(`/upload/statement/${imp.id}`)
      } else {
        const batch = await uploadStatementBatch({ accountId, files: list, onProgress: setProgress })
        // The files that could not be taken are only in this answer: the batch page shows them from here.
        navigate(`/upload/statements/batch/${batch.batch_id}`, {
          state: { problems: batch.files.filter((f) => f.error) },
        })
      }
    } catch (err) {
      setError(errorMessage(err, list.length > 1))
      setProgress(null)
    }
  }

  if (accounts === null) return null
  if (accounts.length === 0) {
    return (
      <p className="sync-hint">
        Add a bank, credit card or wallet account first, then import its statement here.
      </p>
    )
  }

  return (
    <>
      <div className="sync-field">
        <label htmlFor="statement-account">Account</label>
        <select id="statement-account" value={accountId} onChange={(e) => setAccountId(e.target.value)} disabled={busy}>
          {accounts.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </div>
      <div className="sync-actions">
        <button type="button" className="btn btn-primary" disabled={busy || !accountId} onClick={() => inputRef.current?.click()}>
          Choose the files
        </button>
      </div>
      <input
        ref={inputRef}
        type="file"
        accept=".csv,.xlsx,.pdf,text/csv,application/pdf,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        multiple
        hidden
        onChange={(e) => {
          handleFiles(Array.from(e.target.files || []))
          e.target.value = ''
        }}
      />
      {busy && (
        <div className="upload-progress glass" role="progressbar" aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
          <div className="upload-progress__bar" style={{ width: `${progress}%` }} />
          <span className="upload-progress__label">{progress < 100 ? `Uploading ${progress}%` : 'Reading the statements…'}</span>
        </div>
      )}
      {error && (
        <p role="alert" className="upload-error">
          {error}
        </p>
      )}
      <p className="sync-hint">
        Choose up to {MAX_FILES} statements at once, CSV, Excel and PDF in any mix. You set the columns once and check one
        combined preview before anything is added. PDF statements are read page by page. Pages without a clear table are
        read by the model and marked for checking.
      </p>
    </>
  )
}
