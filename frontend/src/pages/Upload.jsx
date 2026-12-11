import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getAiStatus, uploadReceipt } from '../api/ai.js'
import CameraCapture from '../components/upload/CameraCapture.jsx'
import FileUpload from '../components/upload/FileUpload.jsx'
import UploadStatus from '../components/upload/UploadStatus.jsx'
import '../components/upload/Upload.css'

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
  const [paidInCash, setPaidInCash] = useState(false)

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
      const task = await uploadReceipt(file, { onProgress: setProgress, paidInCash })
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
    <div className="page-container page-container--narrow">
      <h1 className="page-title">Upload receipt</h1>

      {working > 0 && (
        <Link to="/processing" className="upload-processing-chip">
          {working} processing
        </Link>
      )}

      {taskId ? (
        <>
          <p className="upload-status__detail">
            Sent. <Link to="/processing">Track it in Processing</Link>
          </p>
          <UploadStatus taskId={taskId} onReset={reset} />
        </>
      ) : (
        <div className="upload-options">
          <label className="upload-cash">
            <input type="checkbox" checked={paidInCash} disabled={busy} onChange={(e) => setPaidInCash(e.target.checked)} />
            Paid in cash
          </label>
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

      <p className="upload-sync-note">
        Bank statements, old mail and holdings: <Link to="/sync">Sync data</Link>
      </p>
    </div>
  )
}
