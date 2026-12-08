import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getAiStatus, uploadReceipt } from '../api/ai.js'
import CameraCapture from '../components/upload/CameraCapture.jsx'
import FileUpload from '../components/upload/FileUpload.jsx'
import UploadStatus from '../components/upload/UploadStatus.jsx'
import StatementUpload from '../components/statements/StatementUpload.jsx'
import '../components/upload/Upload.css'
import '../components/statements/Statements.css'

function uploadErrorMessage(err) {
  const status = err.response?.status
  if (status === 413) return 'That file is too large.'
  if (status === 415) return 'Unsupported file type. Use PDF, JPEG, PNG or HEIC.'
  return err.response?.data?.detail || 'Upload failed. Please try again.'
}

export default function Upload() {
  const [progress, setProgress] = useState(null)
  const [taskId, setTaskId] = useState(null)
  const [error, setError] = useState('')
  const busy = progress !== null
  const inFlight = useRef(false)
  const [working, setWorking] = useState(0)
  const [mode, setMode] = useState('receipt') // 'receipt' | 'statement'

  const refreshWorking = useCallback(() => {
    getAiStatus()
      .then((st) => setWorking(st.queued + st.processing))
      .catch(() => {})
  }, [])

  useEffect(() => {
    refreshWorking()
  }, [refreshWorking])

  async function handleFile(file) {
    if (inFlight.current) return
    inFlight.current = true
    setError('')
    setProgress(0)
    try {
      const task = await uploadReceipt(file, { onProgress: setProgress })
      setTaskId(task.id)
      refreshWorking()
    } catch (err) {
      setError(uploadErrorMessage(err))
    } finally {
      inFlight.current = false
      setProgress(null)
    }
  }

  function reset() {
    setTaskId(null)
    setError('')
  }

  return (
    <div className="page-container">
      <h1 className="section-title">{mode === 'receipt' ? 'Upload receipt' : 'Import bank statement'}</h1>

      <div className="upload-mode" role="tablist">
        {[
          ['receipt', 'Receipt'],
          ['statement', 'Bank statement'],
        ].map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={mode === key}
            className={`upload-mode__tab${mode === key ? ' upload-mode__tab--active' : ''}`}
            onClick={() => setMode(key)}
          >
            {label}
          </button>
        ))}
      </div>

      {working > 0 && (
        <Link to="/processing" className="upload-processing-chip">
          {working} processing
        </Link>
      )}

      {mode === 'statement' ? (
        <StatementUpload />
      ) : taskId ? (
        <>
          <p className="upload-status__detail">
            Sent. <Link to="/processing">Track it in Processing</Link>
          </p>
          <UploadStatus taskId={taskId} onReset={reset} />
        </>
      ) : (
        <div className="upload-options">
          <CameraCapture onFile={handleFile} disabled={busy} />
          <FileUpload onFile={handleFile} disabled={busy} />
          {busy && (
            <div className="upload-progress glass" role="progressbar" aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
              <div className="upload-progress__bar" style={{ width: `${progress}%` }} />
              <span className="upload-progress__label">Uploading {progress}%</span>
            </div>
          )}
          {error && (
            <p role="alert" className="upload-error">
              {error}
            </p>
          )}
        </div>
      )}
    </div>
  )
}
