import { useRef, useState } from 'react'
import { uploadReceipt } from '../api/ai.js'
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

  async function handleFile(file) {
    if (inFlight.current) return
    inFlight.current = true
    setError('')
    setProgress(0)
    try {
      const task = await uploadReceipt(file, { onProgress: setProgress })
      setTaskId(task.id)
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
      <h1 className="section-title">Upload receipt</h1>

      {taskId ? (
        <UploadStatus taskId={taskId} onReset={reset} />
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
