import { useRef, useState } from 'react'

const ACCEPT = 'application/pdf,image/jpeg,image/png,image/heic,image/heif,.pdf,.jpg,.jpeg,.png,.heic,.heif'
const ALLOWED_EXT = /\.(pdf|jpe?g|png|heic|heif)$/i

function isAllowed(file) {
  return ALLOWED_EXT.test(file.name) || /^(application\/pdf|image\/(jpeg|png|heic|heif))$/.test(file.type)
}

// Library picker + drag-and-drop zone for PDFs and images.
export default function FileUpload({ onFile, disabled }) {
  const inputRef = useRef(null)
  const [dragging, setDragging] = useState(false)
  const [error, setError] = useState('')

  function accept(file) {
    if (!file) return
    if (!isAllowed(file)) {
      setError('Only PDF, JPEG, PNG or HEIC files are supported.')
      return
    }
    setError('')
    onFile(file)
  }

  function handleDrop(event) {
    event.preventDefault()
    setDragging(false)
    if (disabled) return
    accept(event.dataTransfer.files?.[0])
  }

  return (
    <div>
      <div
        className={`upload-drop glass${dragging ? ' upload-drop--active' : ''}`}
        onDragOver={(e) => {
          e.preventDefault()
          if (!disabled) setDragging(true)
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={handleDrop}
      >
        <p className="upload-drop__title">Drop a receipt here</p>
        <p className="upload-drop__hint">PDF, JPEG, PNG or HEIC</p>
        <button type="button" className="btn btn-secondary" disabled={disabled} onClick={() => inputRef.current?.click()}>
          Choose a file or photo
        </button>
        <input
          ref={inputRef}
          type="file"
          accept={ACCEPT}
          hidden
          onChange={(e) => {
            accept(e.target.files?.[0])
            e.target.value = ''
          }}
        />
      </div>
      {error && (
        <p role="alert" className="upload-error">
          {error}
        </p>
      )}
    </div>
  )
}
