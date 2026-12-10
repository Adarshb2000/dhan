import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { listAccounts } from '../../api/accounts.js'
import { uploadStatement } from '../../api/statements.js'
import './Statements.css'

const ALLOWED = /\.(csv|xlsx|pdf)$/i
// Only these can import a statement. A fixed deposit, cash and a brokerage account have none (the server refuses them too).
const ACCOUNT_TYPES = ['bank', 'credit_card', 'wallet']

function errorMessage(err) {
  const status = err.response?.status
  if (status === 413) return 'That file is larger than 10 MB.'
  if (status === 415) return err.response?.data?.detail || 'Upload a .csv, .xlsx or .pdf file.'
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : 'Upload failed. Please try again.'
}

// Sync data page, "Bank and card statements": pick the account, choose the file, then the preview screen.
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

  async function handleFile(file) {
    if (!file || busy) return
    if (!ALLOWED.test(file.name)) {
      setError(/\.xls$/i.test(file.name) ? 'Save it as .xlsx or CSV.' : 'Upload a .csv, .xlsx or .pdf file.')
      return
    }
    setError('')
    setProgress(0)
    try {
      const imp = await uploadStatement({ accountId, file, onProgress: setProgress })
      navigate(`/upload/statement/${imp.id}`)
    } catch (err) {
      setError(errorMessage(err))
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
          Choose the file
        </button>
      </div>
      <input
        ref={inputRef}
        type="file"
        accept=".csv,.xlsx,.pdf,text/csv,application/pdf,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        hidden
        onChange={(e) => {
          handleFile(e.target.files?.[0])
          e.target.value = ''
        }}
      />
      {busy && (
        <div className="upload-progress glass" role="progressbar" aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
          <div className="upload-progress__bar" style={{ width: `${progress}%` }} />
          <span className="upload-progress__label">{progress < 100 ? `Uploading ${progress}%` : 'Reading the statement…'}</span>
        </div>
      )}
      {error && (
        <p role="alert" className="upload-error">
          {error}
        </p>
      )}
      <p className="sync-hint">
        PDF statements are read page by page. Pages without a clear table are read by the model and marked for checking.
      </p>
    </>
  )
}
